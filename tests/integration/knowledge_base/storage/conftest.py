"""在 storage 测试目录内唯一执行 PG18 首次安装并共享 session fixture。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from knowledge_base.adapters.postgres.migrations import apply_catalog_schema

# pytest 在此注册同目录共用的资料与空间 fixture。
from tests.integration.knowledge_base.storage.postgres_analysis_test_support import (
    analysis_pg_seed,  # noqa: F401
    registered_space,  # noqa: F401
)
from tests.integration.knowledge_base.storage.postgres_integration_support import _connect_v1, _Pg18Harness

_MIGRATOR_DSN_ENV = "LYRAFLOCK_KB_A_POSTGRES_DSN"
_SECRET_ROOT_ENV = "LYRAFLOCK_KB_A_POSTGRES_SECRET_ROOT"


@pytest.fixture(scope="session")
def pg18() -> _Pg18Harness:
    """每个 storage pytest session 只在显式空库执行一次 fresh install。"""

    dsn = os.environ.get(_MIGRATOR_DSN_ENV)
    secret_root_value = os.environ.get(_SECRET_ROOT_ENV)
    if dsn is None and secret_root_value is None:
        pytest.skip(f"仅在显式设置 {_MIGRATOR_DSN_ENV} 或 {_SECRET_ROOT_ENV} 的一次性空测试库执行")
    if secret_root_value is None and dsn is not None:
        assert dsn.strip(), "显式 PostgreSQL 测试 DSN 不能为空，不能使用驱动默认数据库"
    secret_root = None if secret_root_value is None else Path(secret_root_value)
    if secret_root is not None:
        assert secret_root.is_absolute() and secret_root.is_dir() and not secret_root.is_symlink()
    import psycopg as driver
    with _connect_v1(
        driver,
        role="migrator",
        migrator_dsn=dsn,
        secret_root=secret_root,
    ) as connection:
        initial_result = apply_catalog_schema(connection)
    # fresh-install 证据不能由已安装库上的 no-op 冒充。
    assert initial_result.status == "applied"
    return _Pg18Harness(
        driver=driver,
        migrator_dsn=dsn,
        secret_root=secret_root,
        initial_result=initial_result,
    )
