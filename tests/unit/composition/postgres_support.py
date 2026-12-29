"""组合根测试的显式 PostgreSQL Secret，保留正式加载和所有权校验。"""

import json
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.postgres.connection import open_installation_transaction
from app.infrastructure.storage.recovery.contracts import TombstoneLedgerData
from app.infrastructure.storage.recovery.tombstone_ledger import instance_tombstone_ledger_path, write_tombstone_ledger
from app.settings.config import Settings


def bind_test_postgres(
    settings: Settings, root: Path, databases: dict[str, PostgresDatabase],
) -> Settings:
    """只写当前测试目录内的合成实例凭据，不替换生产 Secret loader 或连接池。"""
    secrets = root / ".local_secrets"
    secrets.mkdir(parents=True, exist_ok=True)
    updates: dict[str, str] = {}
    for name, domain in (("conversation", "app_core"), ("wb_identity", "wb_identity"),
                         ("wb_upload", "wb_upload"), ("wb_ocr", "wb_ocr")):
        profile = databases[domain].profile
        path = secrets / (name + "-postgres.json")
        path.write_text(
            json.dumps({"format": "lyraflock-application-postgres-v1", **asdict(profile)}), encoding="utf-8"
        )
        path.chmod(0o600)
        updates[name + "_postgres_secret_file"] = str(path)
    updates["storage_generation"] = databases["app_core"].profile.storage_generation
    return Settings.model_validate({**settings.model_dump(), **updates})


async def initialize_test_deletion_ledger(root: Path, key: bytes, databases: dict[str, PostgresDatabase]) -> None:
    """为即将启动的应用发布绑定当前数据库代次的空账本和初始化标记。"""
    profile = databases["app_core"].profile
    now = datetime.now(UTC)
    write_tombstone_ledger(
        instance_tombstone_ledger_path(root), key,
        TombstoneLedgerData(now, now, (), database_id=profile.database_id,
                            storage_generation=profile.storage_generation),
        replace_existing=False,
    )
    async with open_installation_transaction(databases["admin"].profile) as connection:
        await connection.execute(
            "UPDATE app_core.storage_metadata SET metadata_value='1' WHERE metadata_key='tombstone_ledger_initialized'"
        )
