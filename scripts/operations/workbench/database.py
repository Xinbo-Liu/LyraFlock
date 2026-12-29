"""在当前实例的空数据库中安装工作台结构、分权凭据和首位管理员。"""

from __future__ import annotations

import json
import os
import secrets
import time
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from agent_contracts.deployment.application_data import ApplicationDataLayout
from agent_contracts.deployment.postgres_roles import application_role_contracts
from app.infrastructure.postgres import PostgresDatabase, PostgresTransaction, PostgresUnavailableError
from app.infrastructure.postgres.connection import initialize_loopback_cluster
from app.infrastructure.postgres.migration import install_database
from app.infrastructure.storage.recovery.contracts import TombstoneLedgerData
from app.infrastructure.storage.recovery.tombstone_ledger import instance_tombstone_ledger_path, write_tombstone_ledger
from business_workbench.accounts import AccountStore
from scripts.operations.application_schema import application_schema_bundles
from scripts.operations.runtime.application_postgres import grant_application_roles, plan_application_roles
from scripts.operations.workbench.instance import WEB_ROLES, Instance, private_file


def _cluster(
    instance: Instance, root: Path, database: str = "postgres", statements: tuple[str, ...] = (),
) -> str:
    """只在全新初始化尚未登记标识时允许读取空集群标识。"""
    identity = root / "system-id"
    return initialize_loopback_cluster(
        port=instance.db_port, password=(root / "owner").read_text().strip(), database=database,
        data_directory=instance.runtime("postgres") / "store/data",
        major=(root / "postgres/data/PG_VERSION").read_text().strip(),
        system_id=identity.read_text() if identity.exists() or (root / "instance.json").exists() else None,
        statements=statements,
    )


def wait_database(instance: Instance, root: Path, *, timeout: float = 90) -> None:
    """新库和恢复库都要证明当前端口对应本实例的系统标识。"""
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        try:
            identifier = _cluster(instance, root)
        except PostgresUnavailableError:
            time.sleep(0.25)
            continue
        identity = root / "system-id"
        if not identity.exists():
            private_file(identity, identifier.encode())
        return
    raise RuntimeError("数据库启动或认证超时")


def _initialize_files(root: Path, instance: Instance) -> None:
    """全新目录先建立可核验的删除账本，初始化失败不会复用残留的密钥。"""
    layout = ApplicationDataLayout.from_root(root / "web")
    layout.upload_root.mkdir(mode=0o700)
    layout.durable_state_root.mkdir(mode=0o700)
    key = secrets.token_bytes(32)
    private_file(layout.backup_key_file, key)
    now = datetime.now(UTC)
    write_tombstone_ledger(
        instance_tombstone_ledger_path(layout.root), key,
        TombstoneLedgerData(now, now, (), database_id=instance.database_id,
                            storage_generation=instance.storage_generation),
        replace_existing=False,
    )
    for path in (layout.root, *layout.root.rglob("*")):
        os.chown(path, instance.web_uid, instance.web_uid, follow_symlinks=False)


async def bootstrap(
    root: Path, instance: Instance, username: str, password: str,
) -> None:
    """沿用应用迁移、职责授权和初始化用例。运行身份不持有迁移或备份口令。"""
    plan = plan_application_roles(
        deployment_kind="workbench", instance_id=instance.storage_instance_id,
        database_id=instance.database_id, storage_generation=instance.storage_generation,
        database_name="lyraflock", host="localhost", hostaddr="127.0.0.1", port=instance.db_port, sslmode="disable",
    )
    _cluster(instance, root, statements=plan.cluster_statements)
    maintenance = ",".join(plan.roles[name] for name, (_domain, purpose) in
                           application_role_contracts("workbench").items() if purpose == "maintenance")
    _cluster(instance, root, plan.database_name, (
        f"GRANT EXECUTE ON FUNCTION pg_catalog.pg_switch_wal() TO {maintenance}",
    ))

    _initialize_files(root, instance)

    async def finalize(tx: PostgresTransaction) -> None:
        await grant_application_roles(tx, deployment_kind="workbench", roles=plan.roles)
        await tx.execute(
            "UPDATE app_core.storage_metadata SET metadata_value='1' WHERE metadata_key='tombstone_ledger_initialized'"
        )
        await tx.execute("UPDATE app_ops.database_identity SET state='ready' WHERE singleton=1")

    await install_database(
        plan.profiles["migration"], deployment_kind="workbench",
        bundles=application_schema_bundles("workbench"), finalize=finalize,
    )
    for name, profile in plan.profiles.items():
        web = name in WEB_ROLES
        target = root / ("access" if web else "admin") / (name + ".json")
        raw = json.dumps({"format": "lyraflock-application-postgres-v1", **asdict(profile)}).encode()
        private_file(target, raw, owner=instance.web_uid if web else 0)
    async with PostgresDatabase(plan.profiles["wb_identity"]) as database:
        accounts = AccountStore(database)
        await accounts.astart()
        await accounts.initialize(username, password, organization_context_ref="default", department_ref="general")
