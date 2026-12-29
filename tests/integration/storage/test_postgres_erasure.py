"""实际关系与WAL目录回读，证明普通DELETE尚未满足物理退休合同。"""

import asyncio
import time

import pytest

from app.infrastructure.async_io import BoundedBlockingIoRunner
from app.infrastructure.postgres import PostgresDatabase, PostgresError
from app.infrastructure.storage.errors import StorageBackupIntegrityError
from app.infrastructure.storage.postgres_erasure import ErasureFilesystem, PostgresPhysicalErasure
from tests.postgres_resources import PostgresTestResource


def test_real_erasure_rewrites_relations_and_retires_online_wal(
    postgres_exclusive_cluster_databases: dict[str, PostgresDatabase],
    postgres_exclusive_cluster_binding: PostgresTestResource,
) -> None:
    """使用合成探针正文，独立读当前目录，绝不把DELETE行数当成物理擦除证据。"""
    pgdata = postgres_exclusive_cluster_binding.pgdata
    assert pgdata is not None
    metadata = pgdata.stat()
    files = ErasureFilesystem(pgdata, metadata.st_dev, metadata.st_ino)
    canary = b"SYNTHETIC-PG-ERASURE-CANARY-20261025"
    operation_ref = "synthetic-erasure-physical"

    async def scenario() -> None:
        admin = postgres_exclusive_cluster_databases["admin"]
        maintenance = postgres_exclusive_cluster_databases["core_maintenance"]
        runtime = postgres_exclusive_cluster_databases["app_core"]
        runner = BoundedBlockingIoRunner(max_workers=1)
        await admin.astart()
        await maintenance.astart()
        await runtime.astart()
        try:
            async with admin.transaction() as connection:
                await connection.execute("CREATE TABLE app_core.erasure_probe(body BYTEA NOT NULL)")
                await connection.execute(
                    f"GRANT SELECT,MAINTAIN ON app_core.erasure_probe TO {maintenance.profile.user}"
                )
                await connection.execute("INSERT INTO app_core.erasure_probe VALUES(%s)", (canary * 100,))
            async with admin.transaction() as connection:
                old = await connection.fetch_one(
                    "SELECT pg_catalog.pg_relation_filepath('app_core.erasure_probe') AS path"
                )
                assert old is not None
                await connection.execute("DELETE FROM app_core.erasure_probe")
            assert (pgdata / old["path"]).exists()
            with pytest.raises(StorageBackupIntegrityError, match="旧关系文件"):
                files.require_retired((old["path"],), "000000010000000000000001")
            eraser = PostgresPhysicalErasure(maintenance, files, runner)
            result = await eraser.execute(operation_ref, 1, deadline=time.monotonic() + 120)
            assert not (pgdata / old["path"]).exists()
            assert result["cleanup_revision"] == 1
            observer = PostgresPhysicalErasure(maintenance, files, runner)
            independently_observed = await observer.observe(operation_ref, 1, deadline=time.monotonic() + 10)
            assert independently_observed["physical_inventory_digest"] == result["physical_inventory_digest"]
            for path in (pgdata / "pg_wal").iterdir():
                if path.is_file() and len(path.name) == 24:
                    with path.open("rb") as stream:
                        while chunk := stream.read(1024 * 1024):
                            assert canary not in chunk
            with pytest.raises(PostgresError) as rejected:
                async with runtime.transaction() as connection:
                    await connection.execute("UPDATE app_core.physical_erasure_obligations SET state='wal_retired'")
            assert rejected.value.sqlstate == "42501"
        finally:
            await runtime.aclose()
            await maintenance.aclose()
            await admin.aclose()
            await runner.aclose()

    asyncio.run(scenario())
