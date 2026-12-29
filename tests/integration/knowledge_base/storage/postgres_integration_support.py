"""同目录 PostgreSQL 集成测试共享的 harness 与角色凭据连接器。"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from knowledge_base.adapters.postgres.migrations import MigrationResult

_ROLE_DSN_ENV = {
    "control": "LYRAFLOCK_KB_A_CONTROL_POSTGRES_DSN",
    "import_build": "LYRAFLOCK_KB_A_IMPORT_BUILD_POSTGRES_DSN",
    "query": "LYRAFLOCK_KB_A_QUERY_POSTGRES_DSN",
}
_ROLE_SECRET_FILE = {
    "migrator": "postgres_migrator_credentials",
    "control": "postgres_control_service_credentials",
    "import_build": "postgres_import_build_service_credentials",
    "query": "postgres_query_reader_credentials",
}


@dataclass(frozen=True, slots=True)
class _Pg18Harness:
    """保存同一测试 session 的显式驱动、迁移凭据和首次安装结果。"""

    driver: Any
    migrator_dsn: str | None
    secret_root: Path | None
    initial_result: MigrationResult

    def connect(self, role: str = "migrator") -> Any:
        """用共享凭据读取器建立同步 PostgreSQL 角色连接。"""

        return _connect_v1(
            self.driver,
            role=role,
            migrator_dsn=self.migrator_dsn,
            secret_root=self.secret_root,
        )

    async def connect_async(self, role: str = "query") -> Any:
        """用共享凭据读取器建立异步 PostgreSQL 角色连接。"""

        return await _connect_async_v1(
            self.driver,
            role=role,
            migrator_dsn=self.migrator_dsn,
            secret_root=self.secret_root,
        )


def _connection_parameters_v1(
    *,
    role: str,
    migrator_dsn: str | None,
    secret_root: Path | None,
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    """只从显式 DSN 或受控 Secret 文件解析某一闭集角色的连接参数。"""

    if secret_root is not None:
        try:
            credential_name = _ROLE_SECRET_FILE[role]
        except KeyError as error:
            raise AssertionError(f"unknown PostgreSQL integration role: {role}") from error
        credential_path = secret_root / credential_name
        document = json.loads(credential_path.read_bytes())
        assert isinstance(document, dict) and set(document) == {
            "connect_timeout",
            "dbname",
            "host",
            "password",
            "port",
            "sslmode",
            "user",
        }
        return (), document

    if role == "migrator":
        dsn = migrator_dsn
    else:
        try:
            env_name = _ROLE_DSN_ENV[role]
        except KeyError as error:
            raise AssertionError(f"unknown PostgreSQL integration role: {role}") from error
        dsn = os.environ.get(env_name)
        if dsn is None:
            pytest.skip(f"需显式设置 {env_name} 才能验证 {role} 登录角色")
    assert dsn is not None
    assert dsn.strip(), "显式 PostgreSQL 测试角色 DSN 不能为空，不能使用驱动默认数据库"
    return (dsn,), {}


def _connect_v1(
    driver: Any,
    *,
    role: str,
    migrator_dsn: str | None,
    secret_root: Path | None,
) -> Any:
    """从共享的显式凭据读取路径建立同步测试角色连接。"""

    args, kwargs = _connection_parameters_v1(
        role=role,
        migrator_dsn=migrator_dsn,
        secret_root=secret_root,
    )
    return driver.connect(*args, **kwargs, autocommit=False)


async def _connect_async_v1(
    driver: Any,
    *,
    role: str,
    migrator_dsn: str | None,
    secret_root: Path | None,
) -> Any:
    """从共享的显式凭据读取路径建立异步测试角色连接。"""

    args, kwargs = _connection_parameters_v1(
        role=role,
        migrator_dsn=migrator_dsn,
        secret_root=secret_root,
    )
    return await driver.AsyncConnection.connect(*args, **kwargs, autocommit=False)
