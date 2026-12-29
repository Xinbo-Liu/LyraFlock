"""原生 PostgreSQL 只读事务跨查询必须保持同一 revision 快照。"""

import asyncio

import pytest

from app.infrastructure.postgres import PostgresDatabase

pytestmark = pytest.mark.integration


def test_read_only_transaction_keeps_snapshot_across_concurrent_commit(
    postgres_core_database: PostgresDatabase,
) -> None:
    """RR 读端不阻塞并行提交；本事务仍读旧修订，下一事务可见新修订。"""

    async def scenario() -> None:
        database = postgres_core_database
        await database.astart()
        query = "SELECT metadata_value FROM storage_metadata WHERE metadata_key='snapshot_test'"
        try:
            async with database.transaction() as setup:
                await setup.execute("INSERT INTO storage_metadata VALUES ('snapshot_test','revision-a')")
            async with database.transaction(read_only=True) as reader:
                first = await reader.fetch_one(query)
                assert first is not None and first["metadata_value"] == "revision-a"
                async with database.transaction() as writer:
                    await writer.execute(
                        "UPDATE storage_metadata SET metadata_value='revision-b' WHERE metadata_key='snapshot_test'"
                    )
                assert await reader.fetch_one(query) == first
            async with database.transaction(read_only=True) as next_reader:
                current = await next_reader.fetch_one(query)
                assert current is not None and current["metadata_value"] == "revision-b"
        finally:
            await database.aclose()

    asyncio.run(scenario())
