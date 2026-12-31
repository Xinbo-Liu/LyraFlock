"""单机容器角色分配、TLS 绑定、已有实例重试及管理员保护的离线用例。"""

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from app.infrastructure.postgres import PostgresDatabase, PostgresError, PostgresTransaction, parse_postgres_profile
from app.infrastructure.postgres.connection import open_workbench_cluster
from scripts.operations.runtime.application_postgres_roles import ApplicationPostgresRolePlan
from scripts.operations.workbench_compose import cluster, database


@pytest.fixture
def config() -> OciWorkbenchConfiguration:
    """模拟一个未接知识库的本机工作台。"""
    return OciWorkbenchConfiguration(
        schema_version=1, storage_instance_id="lyfk-example", database_id="db_example",
        storage_generation="generation_example", public_origin="https://127.0.0.1:8443", knowledge_network=None,
    )


@pytest.fixture
def intent(config: OciWorkbenchConfiguration) -> cluster.ClusterIntent:
    """独立生成一组职责口令，用于同一安装的重试。"""
    first = cluster.role_plan(config, "172.19.0.2", None)
    return cluster.ClusterIntent(
        instance_id=config.storage_instance_id, database_id=config.database_id,
        storage_generation=config.storage_generation, system_id="123456789", reference="a" * 64,
        initial_address="172.19.0.2", passwords={key: value.password for key, value in first.profiles.items()},
    )


def test_resume_preserves_credentials_without_pin_to_old_address(
    config: OciWorkbenchConfiguration, intent: cluster.ClusterIntent, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = cluster.role_plan(config, "172.19.0.8", intent)
    assert len(plan.profiles) == 13
    files: dict[Path, bytes] = {}

    def publish(path: Path, data: bytes, *, owner: int) -> None:
        assert owner == 10001
        files[path] = data

    monkeypatch.setattr(cluster, "publish", publish)
    monkeypatch.setattr(cluster, "read_secret", lambda path, **kwargs: files[path])
    cluster.runtime_profiles(plan, intent, initializing=True)
    assert {path.name for path in files} == {
        "app_core_postgres", "wb_identity_postgres", "wb_upload_postgres", "wb_ocr_postgres",
    }
    for key, profile in plan.profiles.items():
        assert profile.password == intent.passwords[key]
        assert (profile.hostaddr, profile.sslmode, profile.host) == ("172.19.0.8", "verify-full", "db")
        assert profile.password.encode() not in intent.proof("database")
        if profile.purpose == "runtime":
            actual = parse_postgres_profile(files[cluster.SECRETS / f"{key}_postgres"])
            assert actual == replace(profile, hostaddr=intent.initial_address)
    files[cluster.SECRETS / "wb_identity_postgres"] = files[cluster.SECRETS / "app_core_postgres"]
    with pytest.raises(ValueError, match="standalone_runtime_profile_mismatch"):
        cluster.runtime_profiles(plan, intent, initializing=False)


def test_partial_or_reused_role_secrets_are_never_regenerated(
    config: OciWorkbenchConfiguration, intent: cluster.ClusterIntent,
) -> None:
    for saved in ({}, {**intent.passwords, "backup": intent.passwords["migration"]},
                  {**intent.passwords, "migration": "invalid'"}):
        with pytest.raises(ValueError):
            cluster.role_plan(config, "172.19.0.8", intent.model_copy(update={"passwords": saved}))
    with pytest.raises(ValueError, match="binding_mismatch"):
        cluster.role_plan(config.model_copy(update={"database_id": "other"}), "172.19.0.8", intent)


def test_owner_connection_forbids_tls_downgrade_and_unbound_creation(config: OciWorkbenchConfiguration) -> None:
    async def exercise() -> None:
        profile = cluster.role_plan(config, "172.19.0.2", None).profiles["migration"]
        with pytest.raises(PostgresError, match="binding_invalid"):
            async with open_workbench_cluster(replace(profile, sslmode="disable"), owner_password="test"):
                pytest.fail("不得连接降级的引导端点")
        with pytest.raises(PostgresError, match="binding_invalid"):
            async with open_workbench_cluster(profile, owner_password="test", create_database=True):
                pytest.fail("未登记集群不得建库")

    asyncio.run(exercise())


def test_guard_must_identify_the_same_database_volume(monkeypatch: pytest.MonkeyPatch) -> None:
    reader = MagicMock(return_value=b"123456789\n")
    monkeypatch.setattr(cluster, "read_exact_regular_file_v1", reader)
    cluster._require_guard_binding("123456789")
    reader.assert_called_once_with(
        Path("/run/lyfk-locks/cluster"), owner_uid=0, owner_gid=0, mode=0o444, maximum_bytes=21,
    )
    with pytest.raises(ValueError, match="guard_cluster_mismatch"):
        cluster._require_guard_binding("987654321")


def test_role_recovery_requires_complete_plan_and_matching_database_owner(
    config: OciWorkbenchConfiguration, intent: cluster.ClusterIntent,
) -> None:
    plan = cluster.role_plan(config, "172.19.0.8", intent)
    roles = [{"rolname": role, "marker": intent.reference, "rolreplication": name == "backup", "invalid": False}
             for name, role in plan.roles.items()]
    owned = [{"datname": "lyraflock", "owner": plan.roles["migration"]}]

    async def observed(rows: object, databases: object) -> tuple[bool, bool]:
        tx = AsyncMock(spec=PostgresTransaction)
        tx.fetch_all.side_effect = [rows, databases]
        return await cluster._inventory(tx, plan, intent.reference)

    assert asyncio.run(observed([], [])) == (False, False)
    assert asyncio.run(observed(roles, [])) == (True, False)
    assert asyncio.run(observed(roles, owned)) == (True, True)
    for rows, dbs in ((roles[:-1], []), ([{**roles[0], "marker": "b" * 64}, *roles[1:]], owned),
                      (roles, [{"datname": "lyraflock", "owner": "postgres"}])):
        with pytest.raises(ValueError, match="not_owned"):
            asyncio.run(observed(rows, dbs))


def test_read_only_verification_cannot_open_first_install(
    monkeypatch: pytest.MonkeyPatch, config: OciWorkbenchConfiguration, intent: cluster.ClusterIntent,
) -> None:
    monkeypatch.setattr(OciWorkbenchConfiguration, "load", lambda: config)
    plan: ApplicationPostgresRolePlan = cluster.role_plan(config, "172.19.0.8", intent)
    stage = AsyncMock(return_value=(intent, plan))
    monkeypatch.setattr(database, "cluster", stage)
    monkeypatch.setattr(database, "read_secret", lambda path: b"missing receipt")
    with pytest.raises(ValueError, match="receipt_mismatch"):
        asyncio.run(database.verify())
    stage.assert_awaited_once_with(config, initializing=False)


def test_completed_instance_does_not_check_old_admin_password_or_reinitialize(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    accounts = AsyncMock()
    monkeypatch.setattr(database, "AccountStore", lambda db: accounts)
    db = cast(PostgresDatabase, MagicMock())
    asyncio.run(database._administrator(db, None))
    accounts.require_initialized_admin.assert_awaited_once()
    accounts.initialize.assert_not_awaited()
    accounts.matches_initial_credentials.assert_not_awaited()
    accounts.is_initialized.return_value = True
    accounts.matches_initial_credentials.return_value = False
    with pytest.raises(ValueError, match="initial_admin_mismatch"):
        asyncio.run(database._administrator(db, "another-password"))
    accounts.initialize.assert_not_awaited()


def test_first_account_requires_creation_audit_before_receipt(monkeypatch: pytest.MonkeyPatch) -> None:
    accounts = AsyncMock()
    accounts.is_initialized.return_value = False
    monkeypatch.setattr(database, "AccountStore", lambda db: accounts)
    connection = MagicMock()
    tx = AsyncMock(spec=PostgresTransaction)
    tx.fetch_one.return_value = None
    connection.transaction.return_value.__aenter__.return_value = tx
    with pytest.raises(ValueError, match="initial_admin_unproven"):
        asyncio.run(database._administrator(connection, "example-password"))
    accounts.initialize.assert_awaited_once_with(
        "admin", "example-password", organization_context_ref="default", department_ref="general",
    )
    accounts.require_initialized_admin.assert_not_awaited()


def test_seal_owner_retries_after_commit_without_opening_another_superuser_connection(
    monkeypatch: pytest.MonkeyPatch, config: OciWorkbenchConfiguration, intent: cluster.ClusterIntent,
) -> None:
    """收回登录后即便最外层安装凭据尚未落盘，也只能读迁移角色和完成回执。"""
    plan = cluster.role_plan(config, "172.19.0.8", intent)
    monkeypatch.setattr(OciWorkbenchConfiguration, "load", lambda: config)
    monkeypatch.setattr(cluster, "cluster", AsyncMock(return_value=(intent, plan)))
    status = AsyncMock(side_effect=[True, False, False])
    monkeypatch.setattr(cluster, "_owner_login", status)
    reads = MagicMock(side_effect=[intent.proof("database"), b"first-login", intent.proof("database")])
    monkeypatch.setattr(cluster, "read_secret", reads)
    connection = MagicMock()
    tx = AsyncMock(spec=PostgresTransaction)
    connection.return_value.__aenter__.return_value = (intent.system_id, tx)
    monkeypatch.setattr(cluster, "open_workbench_cluster", connection)
    asyncio.run(cluster.seal_owner())
    asyncio.run(cluster.seal_owner())
    assert reads.call_count == 3
    assert connection.call_count == 1
    tx.execute.assert_awaited_once_with("ALTER ROLE postgres NOLOGIN")
