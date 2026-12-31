"""单机容器角色分配、TLS 绑定、已有实例重试及管理员保护的离线用例。"""

import asyncio
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from agent_contracts.deployment.storage.generation import StoragePhase
from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from app.infrastructure.postgres import PostgresDatabase, PostgresError, PostgresTransaction, parse_postgres_profile
from app.infrastructure.postgres.connection import open_workbench_cluster
from scripts.operations.runtime.application_postgres_roles import ApplicationPostgresRolePlan
from scripts.operations.storage_generation import service
from scripts.operations.storage_generation.models import StorageGenerationState
from scripts.operations.workbench_compose import cluster, database, setup, volumes
from scripts.operations.workbench_compose.volumes import SECRETS
from tests.unit.deployment.standalone_support import SYSTEM, prepare_installation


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
            actual = parse_postgres_profile(files[SECRETS / f"{key}_postgres"])
            assert actual == replace(profile, hostaddr=intent.initial_address)
    files[SECRETS / "wb_identity_postgres"] = files[SECRETS / "app_core_postgres"]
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
    plan: ApplicationPostgresRolePlan = cluster.role_plan(config, "172.19.0.8", intent)
    stage = AsyncMock(return_value=(intent, plan))
    monkeypatch.setattr(database, "cluster", stage)
    monkeypatch.setattr(database, "read_secret", lambda path: b"missing receipt")
    with pytest.raises(ValueError, match="receipt_mismatch"):
        asyncio.run(database.install(config, None))
    stage.assert_awaited_once_with(config, initializing=False)


def test_cluster_grants_and_owner_must_remain_sealed(
    config: OciWorkbenchConfiguration, intent: cluster.ClusterIntent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首装只在发布前允许引导角色登录，完成后拒绝重新开放和超额授权。"""
    plan = cluster.role_plan(config, intent.initial_address, intent)
    assert plan.cluster_statements == (
        *plan.role_statements, f"CREATE DATABASE lyraflock OWNER {plan.roles['migration']}", *plan.database_grants,
    )
    monkeypatch.setattr(cluster, "CONTROL", tmp_path)
    monkeypatch.setattr(cluster, "DB_ACCESS", tmp_path)
    connection = MagicMock()
    tx = AsyncMock(spec=PostgresTransaction)
    connection.return_value.__aenter__.return_value = tx
    monkeypatch.setattr(cluster, "open_installation_transaction", connection)
    monkeypatch.setattr(cluster, "_inventory", AsyncMock(return_value=(True, True)))
    memberships = [{"rolname": role, "member_of": "pg_checkpoint", "admin_option": False,
                    "inherit_option": True, "set_option": True} for role in plan.maintenance_roles]
    grants = [{"grantee": role, "privilege_type": "CONNECT", "is_grantable": False}
              for key, role in plan.roles.items() if key != "migration"]
    tx.fetch_all.side_effect = [memberships, grants, memberships, grants, memberships, grants, memberships]
    tx.fetch_one.return_value = {"id": intent.system_id, "rolcanlogin": True}
    asyncio.run(cluster._verify_cluster(plan, intent))
    (tmp_path / "installed.json").touch()
    with pytest.raises(ValueError, match="owner_still_enabled"):
        asyncio.run(cluster._verify_cluster(plan, intent))
    tx.fetch_one.return_value = {"id": intent.system_id, "rolcanlogin": False}
    (tmp_path / "owner").touch()
    with pytest.raises(ValueError, match="owner_still_enabled"):
        asyncio.run(cluster._verify_cluster(plan, intent))
    (tmp_path / "owner").unlink()
    asyncio.run(cluster._verify_cluster(plan, intent))
    grants.append({"grantee": "PUBLIC", "privilege_type": "CONNECT", "is_grantable": False})
    with pytest.raises(ValueError, match="database_grants_mismatch"):
        asyncio.run(cluster._verify_cluster(plan, intent))
    memberships[0]["admin_option"] = True
    with pytest.raises(ValueError, match="membership_mismatch"):
        asyncio.run(cluster._verify_cluster(plan, intent))


def test_interrupted_preparation_keeps_original_identity_across_ip_change(
    config: OciWorkbenchConfiguration, intent: cluster.ClusterIntent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """准备事务中断后只允许同一组凭据换址。重试连接用当前地址，持久意图仍绑定原始地址。"""
    runner = MagicMock()
    control = tmp_path / "generation"
    control.mkdir(mode=0o700)
    runner.run = AsyncMock(return_value=b"z" * 32)
    save = AsyncMock()
    require = AsyncMock(return_value=StorageGenerationState.initial())
    install = AsyncMock(side_effect=RuntimeError("interrupted"))
    monkeypatch.setattr(service, "install_database", install)

    def prepare(address: str, saved: cluster.ClusterIntent) -> None:
        plan = cluster.role_plan(config, address, saved)
        operation = service.StorageGenerationService(
            database=PostgresDatabase(plan.profiles["migration"]), control_root=control,
            governance=service.GovernancePaths(tmp_path / "deletions", tmp_path / "revocations", tmp_path / "key"),
            deployment_kind="workbench", runner=runner, upload_root=tmp_path, roles=plan.roles,
        )
        monkeypatch.setattr(operation, "_save", save)
        monkeypatch.setattr(operation, "_require", require)
        monkeypatch.setattr(operation, "_preparation_committed", AsyncMock(return_value=False))
        asyncio.run(operation.prepare_empty_generation(
            expected_revision=require.return_value.revision, registered_hostaddr=saved.initial_address,
        ))

    with pytest.raises(RuntimeError, match="^interrupted$"):
        prepare(intent.initial_address, intent)
    assert save.await_args is not None
    require.return_value = StorageGenerationState(
        revision=1, phase=StoragePhase.PREPARING, preparation=save.await_args.kwargs["preparation"],
    )
    with pytest.raises(RuntimeError, match="^interrupted$"):
        prepare("172.19.0.8", intent)
    assert [call.args[0].hostaddr for call in install.await_args_list] == [intent.initial_address, "172.19.0.8"]
    changed = {**intent.passwords, "migration": "b" * 64}
    with pytest.raises(service.StorageGenerationOperationError, match="preparation_inputs_changed"):
        prepare("172.19.0.8", intent.model_copy(update={"passwords": changed}))
    assert install.await_count == 2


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
    monkeypatch.setattr(cluster, "cluster", AsyncMock(return_value=(intent, plan)))
    status = AsyncMock(side_effect=[True, False, False])
    monkeypatch.setattr(cluster, "_owner_login", status)
    reads = MagicMock(side_effect=[intent.proof("database"), b"first-login", intent.proof("database")])
    monkeypatch.setattr(cluster, "read_secret", reads)
    connection = MagicMock()
    tx = AsyncMock(spec=PostgresTransaction)
    connection.return_value.__aenter__.return_value = (intent.system_id, tx)
    monkeypatch.setattr(cluster, "open_workbench_cluster", connection)
    asyncio.run(cluster.seal_owner(config))
    asyncio.run(cluster.seal_owner(config))
    assert reads.call_count == 3
    assert connection.call_count == 1
    tx.execute.assert_awaited_once_with("ALTER ROLE postgres NOLOGIN")


def test_usage_check_rejects_stale_receipts_and_reports_pending_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """备份和模型配置共用在途任务检查，必须先确认完整回执和物理库。"""
    config = prepare_installation(tmp_path, monkeypatch).config
    asyncio.run(setup._setup(stdin=True))
    control = volumes.CONTROL / "installed.json"
    receipt = control.read_bytes()
    control.write_bytes(b"other")
    intent = SimpleNamespace(system_id="41")
    cluster = AsyncMock(return_value=(intent, SimpleNamespace(profiles={"app_core": "profile"})))
    monkeypatch.setattr(database, "cluster", cluster)
    with pytest.raises(ValueError, match="installation_mismatch"):
        asyncio.run(database.inspect_usage(config))
    cluster.assert_not_awaited()
    control.write_bytes(receipt)
    with pytest.raises(ValueError, match="cluster_mismatch"):
        asyncio.run(database.inspect_usage(config))
    intent.system_id = SYSTEM
    db = MagicMock()
    tx = db.transaction.return_value.__aenter__.return_value
    tx.fetch_one = AsyncMock(side_effect=[{"model_ref": "existing"}, {"found": 1}, None, None])
    monkeypatch.setattr(database, "PostgresDatabase", Mock(return_value=nullcontext(db)))
    monkeypatch.setattr(database, "require_database_binding", Mock())
    assert asyncio.run(database.inspect_usage(config)) == (True, True)
    assert asyncio.run(database.inspect_usage(config)) == (False, False)
    db.transaction.assert_called_with(read_only=True)
