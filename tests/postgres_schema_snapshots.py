"""从独立安装的 PostgreSQL 模板还原业务测试库的结构、权限与初始数据。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from uuid import uuid4

from agent_contracts.deployment.postgres_roles import ApplicationDeploymentKind
from app.infrastructure.postgres import PostgresProfile
from scripts.operations.runtime.application_postgres import database_access_statements
from tests.postgres_resources import (
    TEST_CLUSTER_ADMIN,
    PostgresTestResource,
    cluster_identity_grant,
    run_postgres_docker,
)


class PostgresSchemaSnapshots:
    """为当前 worker 保留各部署类型的模板，业务连接沿用绑定的库名和职责。"""

    def __init__(self, container: str, resource: PostgresTestResource, cleanup: ExitStack) -> None:
        self._container = container
        profiles = dict(resource.profiles)
        self._admin = profiles["admin"]
        endpoint = run_postgres_docker("docker", "port", container, "5432/tcp")
        if self._admin.hostaddr != "127.0.0.1" or endpoint != f"{self._admin.hostaddr}:{self._admin.port}":
            raise ValueError("postgres_test_template_endpoint_mismatch")
        self._roles = [profile.user for profile in profiles.values()]
        self._cleanup = cleanup
        self._templates: dict[ApplicationDeploymentKind, str] = {}
        session = uuid4().hex
        self._candidate, self._retired = f"candidate_{session}", f"retired_{session}"
        identity = self._psql(
            self._admin.dbname, self._admin.user,
            "SELECT system_identifier FROM pg_catalog.pg_control_system() "
            "WHERE (SELECT datdba FROM pg_database WHERE datname=current_database())=current_user::regrole "
            f"AND NOT EXISTS (SELECT FROM pg_database WHERE datname IN ('{self._candidate}','{self._retired}'))",
        )
        if identity != resource.system_identifier:
            raise ValueError("postgres_test_template_binding_mismatch")

    def _psql(self, database: str, user: str, *statements: str) -> str:
        commands = [argument for statement in statements for argument in ("-c", statement)]
        return run_postgres_docker("docker", "exec", self._container, "psql", "-XqwAt", "-v", "ON_ERROR_STOP=1",
                                   "-v", "VERBOSITY=sqlstate", "-U", user, "-d", database, *commands)

    def _control(self, *statements: str) -> None:
        self._psql("postgres", TEST_CLUSTER_ADMIN, *statements)

    def _clone(self, name: str, source: str) -> str:
        return f"CREATE DATABASE {name} TEMPLATE {source} OWNER {self._admin.user} ALLOW_CONNECTIONS false"

    @contextmanager
    def installation(self, kind: ApplicationDeploymentKind) -> Iterator[PostgresProfile | None]:
        """首次使用时交付空库的迁移身份，安装成功并关闭连接后才登记模板。"""
        if kind in self._templates:
            yield None
            return
        name = "fixture_" + uuid4().hex
        self._control(self._clone(name, "template0"))
        with ExitStack() as building:
            building.callback(self._control, f"DROP DATABASE {name}")
            self._control(f"REVOKE ALL ON DATABASE {name} FROM PUBLIC; ALTER DATABASE {name} ALLOW_CONNECTIONS true")
            self._psql(name, TEST_CLUSTER_ADMIN, cluster_identity_grant(self._admin.user))
            yield replace(self._admin, dbname=name)
            self._control(f"ALTER DATABASE {name} ALLOW_CONNECTIONS false")
            self._cleanup.enter_context(building.pop_all())
        self._templates[kind] = name

    def restore(self, kind: ApplicationDeploymentKind) -> None:
        """以一次管理连接复制模板、原子交换库名并删除旧库。"""
        candidate, retired = self._candidate, self._retired
        active = self._admin.dbname
        statements = (
            *database_access_statements(candidate, self._roles),
            f"ALTER DATABASE {active} RENAME TO {retired}",
            f"ALTER DATABASE {retired} ALLOW_CONNECTIONS false",
            f"ALTER DATABASE {candidate} RENAME TO {active}",
            f"ALTER DATABASE {active} ALLOW_CONNECTIONS true",
        )
        try:
            # CREATE 和 DROP 各自提交。中间的一条多语句命令在同一事务中切换授权和库名。
            self._control(self._clone(candidate, self._templates[kind]), "; ".join(statements),
                          f"DROP DATABASE {retired}")
        except BaseException as error:
            for name in (candidate, retired):
                drop = f"DROP DATABASE IF EXISTS {name}"
                try:
                    self._control(drop)
                except Exception as cleanup_error:
                    error.add_note(f"临时数据库回收失败：{cleanup_error}")
                    self._cleanup.callback(self._control, drop)
            raise
