"""工作台 PostgreSQL 测试共用上传文件根、结构登记异常和查询断言。"""

import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path

from app.infrastructure.postgres import PostgresDatabase, PostgresTransaction
from business_workbench.uploads import UploadStore


async def create_upload_store(
    root: Path,
    database: PostgresDatabase,
    *,
    clock: Callable[[], float] = time.time,
) -> UploadStore:
    """仅准备测试拥有的私有文件根，数据库由真实PG fixture安装。"""
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    store = UploadStore(root, database, clock=clock)
    await store.astart()
    return store


async def _values(tx: PostgresTransaction, sql: str, params: tuple[object, ...] = ()) -> tuple[object, ...]:
    """测试通过列顺序比较固定 SELECT 的实际 PostgreSQL 结果。"""
    row = await tx.fetch_one(sql, params)
    assert row is not None
    return tuple(row.values())


async def unrecognized_registrations(admin: PostgresDatabase, domain: str) -> AsyncIterator[str]:
    """每次只改变一种登记事实，启动拒绝后核对该行原样保留，最后检查缺失登记。"""
    query = "SELECT * FROM app_ops.schema_versions WHERE domain=%s"
    async with admin.transaction(read_only=True) as tx:
        original = await tx.fetch_one(query, (domain,))
    assert original is not None
    version = original["schema_version"]
    fingerprint, generation = original["schema_fingerprint"], original["storage_generation"]
    for identity in (
        (version + 1, fingerprint, generation), (version, "sha256:" + "0" * 64, generation),
        (version, fingerprint, generation + "-other"), None,
    ):
        async with admin.transaction() as tx:
            if identity is None:
                await tx.execute("DELETE FROM app_ops.schema_catalog WHERE domain=%s", (domain,))
                await tx.execute("DELETE FROM app_ops.schema_versions WHERE domain=%s", (domain,))
            else:
                await tx.execute("UPDATE app_ops.schema_versions SET schema_version=%s,schema_fingerprint=%s,"
                                 "storage_generation=%s WHERE domain=%s", (*identity, domain))
            damaged = await tx.fetch_one(query, (domain,))
        yield "postgres_schema_catalog_drift" if identity is None else "postgres_schema_identity_mismatch"
        async with admin.transaction(read_only=True) as tx:
            assert await tx.fetch_one(query, (domain,)) == damaged
