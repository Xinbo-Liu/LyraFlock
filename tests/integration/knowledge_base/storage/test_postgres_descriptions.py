"""在共享真实 PostgreSQL 空库安装后验证说明覆盖、结构身份与原子发布。"""

from __future__ import annotations

import pytest

from knowledge_base.adapters.postgres.descriptions import (
    inspect_postgres_descriptions,
    sync_postgres_descriptions,
)
from knowledge_base.adapters.postgres.migrations import read_catalog_snapshot
from tests.integration.knowledge_base.storage.postgres_integration_support import _Pg18Harness


def test_native_descriptions_keep_structure_and_rollback(pg18: _Pg18Harness) -> None:
    """已有结构不变时仍发布说明；回滚撤销全部注释，并允许无差异重试。"""
    with pg18.connect(role="migrator") as connection:
        before = read_catalog_snapshot(connection)
        # 合成版本标签不能改变真实目录身份；对象说明由独立资源同步。
        with connection.cursor() as cursor:
            cursor.execute('SET LOCAL ROLE "kb_control_owner"')
            cursor.execute("COMMENT ON SCHEMA kb_control IS 'knowledge_base/v0.1.0'")
            cursor.execute("RESET ROLE")
        connection.commit()
        old = inspect_postgres_descriptions(connection)
        assert old.status == "current"
        assert old.difference.complete
        with pytest.raises(RuntimeError, match="rollback verification"), connection.transaction():
            first = sync_postgres_descriptions(connection, apply=True)
            assert first.structure_status == "no_op"
            assert first.applied_count > 0
            assert not inspect_postgres_descriptions(connection).difference.changed
            raise RuntimeError("rollback verification")
        assert inspect_postgres_descriptions(connection).difference == old.difference
        applied = sync_postgres_descriptions(connection, apply=True)
        assert applied.applied_count == len(old.difference.changed)
        assert sync_postgres_descriptions(connection, apply=True).applied_count == 0
        assert read_catalog_snapshot(connection) == before
