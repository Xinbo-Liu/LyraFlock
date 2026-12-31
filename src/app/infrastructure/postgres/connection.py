"""以受限异步池执行原生 PostgreSQL 事务；此模块独占应用侧驱动依赖。

不重试事务或外部副作用。提交阶段的断线有独立故障类型，调用方必须根据稳定业务键对账。
池和锁等待各限一秒、普通语句五秒、事务空闲十秒，并接受更短的业务截止时间。
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import os
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from types import TracebackType
from typing import Any, Self

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, PoolTimeout, TooManyRequests

from agent_contracts.foundation.exceptions import await_owned_task
from app.infrastructure.postgres.catalog import SCHEMA_REGISTRATIONS, catalog_fingerprint
from app.infrastructure.postgres.contracts import (
    POSTGRES_CONNECT_TIMEOUT_SECONDS,
    POSTGRES_POOL_TIMEOUT_SECONDS,
    PostgresCommitOutcomeUnknown,
    PostgresError,
    PostgresIntegrityError,
    PostgresProfile,
    PostgresUnavailableError,
)
from app.infrastructure.postgres.credentials import load_postgres_profile

type PostgresRow = Mapping[str, Any]
type _Connection = psycopg.AsyncConnection[PostgresRow]


def _database_error(exc: psycopg.Error, *, committing: bool = False) -> PostgresError:
    """仅把 SQLSTATE 分类交付给业务层，不传播驱动原始异常内容。"""
    state = exc.sqlstate
    if committing and (state is None or state.startswith("08") or state in {"57P01", "57P02", "57P03"}):
        return PostgresCommitOutcomeUnknown("postgres_commit_outcome_unknown", sqlstate=state)
    if state and state.startswith("23"):
        return PostgresIntegrityError("postgres_integrity_conflict", sqlstate=state)
    if state in {"40001", "40P01", "55P03", "57014"}:
        return PostgresUnavailableError("postgres_transaction_rejected", sqlstate=state)
    return PostgresUnavailableError("postgres_operation_failed", sqlstate=state)


def initialize_loopback_cluster(
    *, port: int, password: str, database: str, data_directory: Path, major: str,
    system_id: str | None, statements: tuple[str, ...] = (),
) -> str:
    """在本机初始库上执行建库阶段的非事务操作。未核实物理身份前只允许读标识。

    CREATE DATABASE 不能包含在迁移事务中。调用端只传已核准的安装计划，
    驱动、身份探测和异常收敛留在此处。建库中断后禁止重放写入。
    """
    _require_clean_environment()
    if (not 1024 <= port <= 65535 or database not in {"postgres", "lyraflock"}
            or not password or (statements and not system_id)):
        raise PostgresError("postgres_bootstrap_binding_invalid")
    try:
        with psycopg.connect(
            host="127.0.0.1", hostaddr="127.0.0.1", port=port, user="lyraflock_owner",
            password=password, dbname=database, sslmode="disable", connect_timeout=3, autocommit=True,
            options="-c search_path=pg_catalog -c statement_timeout=60000 -c lock_timeout=5000",
        ) as connection:
            row = connection.execute(
                "SELECT system_identifier::text, current_setting('data_directory') FROM pg_control_system()"
            ).fetchone()
            if (not row or not isinstance(row[0], str) or row[1] != str(data_directory)
                    or str(connection.info.server_version // 10000) != major
                    or (system_id is not None and row[0] != system_id)):
                raise PostgresError("postgres_bootstrap_identity_mismatch")
            for statement in statements:
                connection.execute(statement)
            return row[0]
    except psycopg.Error as error:
        raise _database_error(error, committing=bool(statements)) from None


def _require_clean_environment() -> None:
    """安装角色和运行角色均禁止环境变量改变连接目标或服务参数。"""
    if any(name.startswith("PG") for name in os.environ):
        raise PostgresError("postgres_ambient_configuration_forbidden")


def _connection_kwargs(profile: PostgresProfile) -> dict[str, Any]:
    """显式固定 libpq 输入；拒绝进程环境绕过可信实例绑定。"""
    _require_clean_environment()
    search_path = ",".join(dict.fromkeys((profile.domain, "app_ops", "pg_catalog")))
    statement_ms, lock_ms, idle_ms = (5000, 1000, 10000)
    if profile.purpose in {"migration", "maintenance", "backup"}:
        statement_ms, lock_ms, idle_ms = (60000, 5000, 60000)
    return {
        "host": profile.host, "hostaddr": profile.hostaddr, "port": profile.port,
        "dbname": profile.dbname, "user": profile.user, "password": profile.password,
        "sslmode": profile.sslmode, "sslrootcert": profile.sslrootcert,
        "connect_timeout": POSTGRES_CONNECT_TIMEOUT_SECONDS,
        "application_name": f"lyraflock:{profile.instance_id}:{profile.domain}:{profile.purpose}",
        "options": (
            f"-c search_path={search_path} -c timezone=UTC -c client_encoding=UTF8"
            " -c default_transaction_isolation=read\\ committed"
            f" -c statement_timeout={statement_ms} -c lock_timeout={lock_ms}"
            f" -c idle_in_transaction_session_timeout={idle_ms}"
        ),
        "autocommit": True, "row_factory": dict_row,
    }


async def _verify_endpoint(connection: _Connection, profile: PostgresProfile) -> None:
    """每条新连接核对端点、PostgreSQL 18 主版本及各用途角色的属性和成员限制。"""
    cursor = await connection.execute(
        "SELECT current_database() AS dbname, current_user AS role, "
        "inet_server_addr()::text AS address, inet_server_port() AS port, "
        "r.rolsuper, r.rolcreatedb, r.rolcreaterole, r.rolreplication, r.rolbypassrls, "
        "EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members m WHERE m.member = r.oid) AS has_memberships "
        "FROM pg_catalog.pg_roles r WHERE r.rolname = current_user"
    )
    row = await cursor.fetchone()
    if (
        row is None or row["dbname"] != profile.dbname or row["role"] != profile.user
        or connection.info.hostaddr != profile.hostaddr or connection.info.port != profile.port
        or connection.info.server_version // 10_000 != 18
    ):
        raise PostgresError("postgres_endpoint_identity_mismatch")
    if profile.purpose in {"runtime", "read_only"} and any(
        row[name] for name in (
            "rolsuper", "rolcreatedb", "rolcreaterole", "rolreplication", "rolbypassrls", "has_memberships",
        )
    ):
        raise PostgresError("postgres_runtime_role_overprivileged")
    if profile.purpose == "backup" and (
        not row["rolreplication"] or row["has_memberships"]
        or any(row[name] for name in ("rolsuper", "rolcreatedb", "rolcreaterole", "rolbypassrls"))
    ):
        raise PostgresError("postgres_backup_role_invalid")


async def _verify_identity(connection: _Connection, profile: PostgresProfile) -> None:
    """拒绝端点正确但指向另一逻辑实例、存储代次或未发布候选的连接。"""
    cursor = await connection.execute(
        "SELECT instance_id, database_id, storage_generation, state FROM app_ops.database_identity WHERE singleton=1"
    )
    row = await cursor.fetchone()
    if row is None or any(row[key] != getattr(profile, key) for key in (
        "instance_id", "database_id", "storage_generation"
    )):
        raise PostgresError("postgres_database_identity_mismatch")
    if profile.purpose in {"runtime", "read_only"} and row["state"] != "ready":
        raise PostgresUnavailableError("postgres_database_not_published")


class PostgresTransaction:
    """只向存储域暴露参数化 SQL 和事务级窄锁，不暴露驱动或手工提交。"""

    def __init__(
        self, connection: _Connection, *, deadline: float | None = None, budget: asyncio.Timeout | None = None,
        statement_limit_ms: int = 5000, lock_limit_ms: int = 1000,
    ) -> None:
        self._connection = connection
        self._deadline = deadline
        self._active = True
        self._budget = budget
        self._statement_limit_ms, self._lock_limit_ms = statement_limit_ms, lock_limit_ms

    @property
    def in_transaction(self) -> bool:
        """标识事务仍归当前上下文所有，供同事务消息提交端口校验。"""
        return self._active

    def limit_deadline(self, deadline: float) -> None:
        """取得租约行锁后进一步收紧 SQL 与提交截止时间，禁止延长已有预算。"""
        if not self._active or not math.isfinite(deadline):
            raise PostgresError("postgres_transaction_deadline_invalid")
        if self._deadline is None or deadline < self._deadline:
            self._deadline = deadline
            if self._budget is not None:
                self._budget.reschedule(deadline)

    async def _execute(self, sql: str, params: tuple[object, ...]) -> psycopg.AsyncCursor[PostgresRow]:
        if not self._active:
            raise PostgresError("postgres_transaction_closed")
        if self._deadline is not None and time.monotonic() >= self._deadline:
            raise PostgresUnavailableError("postgres_business_deadline_exceeded")
        try:
            if self._deadline is not None:
                milliseconds = max(1, min(self._statement_limit_ms, int((self._deadline - time.monotonic()) * 1000)))
                await self._connection.execute(
                    "SELECT set_config('statement_timeout', %s, true), set_config('lock_timeout', %s, true)",
                    (str(milliseconds), str(min(milliseconds, self._lock_limit_ms))),
                )
            return await self._connection.execute(sql, params)
        except psycopg.Error as exc:
            raise _database_error(exc) from None

    async def execute(self, sql: str, params: tuple[object, ...] = ()) -> int:
        """执行原生 SQL 并返回当前结果的受影响行数。"""
        cursor = await self._execute(sql, params)
        return cursor.rowcount

    async def fetch_one(self, sql: str, params: tuple[object, ...] = ()) -> PostgresRow | None:
        """读取单行列名映射；无数据时返回 None。"""
        cursor = await self._execute(sql, params)
        return await cursor.fetchone()

    async def fetch_all(self, sql: str, params: tuple[object, ...] = ()) -> list[PostgresRow]:
        """读取调用方 SQL 已限定窗口的列名映射。"""
        cursor = await self._execute(sql, params)
        return await cursor.fetchall()

    async def lock(self, namespace: str, key: str, shared: bool = False) -> None:
        """用稳定的带命名空间散列取得事务级锁，统一 absent-row 与撤权保护。"""
        if not namespace or not key or "\x00" in namespace or "\x00" in key:
            raise ValueError("PostgreSQL 业务锁标识非法")
        digest = hashlib.sha256((namespace + "\x00" + key).encode("utf-8")).digest()
        lock_key = int.from_bytes(digest[:8], "big", signed=True)
        sql = "SELECT pg_advisory_xact_lock_shared(%s)" if shared else "SELECT pg_advisory_xact_lock(%s)"
        await self.execute(sql, (lock_key,))


class PostgresDatabase:
    """为单职责管理有界异步池，启动只核对身份，不执行 DDL。"""

    def __init__(self, profile: PostgresProfile) -> None:
        self._profile: PostgresProfile | None = profile
        self._secret_path: Path | None = None
        self._expected_binding: tuple[str, str] | None = None
        self._pool: AsyncConnectionPool[_Connection] | None = None
        self._lifecycle_lock = asyncio.Lock()

    @classmethod
    def from_secret(cls, path: Path, *, domain: str, storage_generation: str) -> PostgresDatabase:
        """构造阶段仅冻结 Secret 路径，读取延迟到 astart。"""
        if not path.is_absolute():
            raise ValueError("PostgreSQL Secret 路径必须已绝对化")
        instance = cls.__new__(cls)
        instance._profile = None
        instance._secret_path = path
        instance._expected_binding = (domain, storage_generation)
        instance._pool = None
        instance._lifecycle_lock = asyncio.Lock()
        return instance

    @property
    def profile(self) -> PostgresProfile:
        """取得已加载的冻结绑定；启动前不得读取延迟 Secret。"""
        if self._profile is None:
            raise PostgresError("postgres_profile_not_loaded")
        return self._profile

    async def __aenter__(self) -> Self:
        """由一次性操作拥有本池的启动、使用和关闭；共享运行时由生命周期监督者管理。"""
        await self.astart()
        return self

    async def __aexit__(
        self, error_type: type[BaseException] | None, error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """关闭成功时保留调用体的原控制异常；真实关闭失败先于调用体失败交付。"""
        async with self._lifecycle_lock:
            if self._pool is not None:
                await self._close_pool(self._pool, protected_control_flow=self._has_control_flow(error))

    @staticmethod
    def _has_control_flow(error: BaseException | None) -> bool:
        """只判断本次作用域传入的控制异常，不改变原异常、完整分组或原因链。"""
        return isinstance(error, asyncio.CancelledError | KeyboardInterrupt | SystemExit) or (
            isinstance(error, BaseExceptionGroup)
            and error.subgroup((asyncio.CancelledError, KeyboardInterrupt, SystemExit)) is not None
        )

    async def astart(self) -> None:
        """显式打开连接池；端点或数据库身份不符时关闭并拒绝启动。"""
        async with self._lifecycle_lock:
            if self._pool is not None:
                return
            if self._profile is None:
                if self._secret_path is None:
                    raise PostgresError("postgres_secret_binding_missing")
                profile = await asyncio.to_thread(load_postgres_profile, self._secret_path)
                if (
                    self._expected_binding != (profile.domain, profile.storage_generation)
                    or profile.purpose != "runtime"
                ):
                    raise PostgresError("postgres_secret_binding_mismatch")
                self._profile = profile

            async def configure(connection: _Connection) -> None:
                await _verify_endpoint(connection, self.profile)
                await _verify_identity(connection, self.profile)

            pool: AsyncConnectionPool[_Connection] = AsyncConnectionPool(
                kwargs=_connection_kwargs(self.profile), min_size=1, max_size=self.profile.max_size,
                open=False, timeout=POSTGRES_POOL_TIMEOUT_SECONDS, max_waiting=64, configure=configure,
                check=AsyncConnectionPool.check_connection, reconnect_timeout=3.0,
                name=f"lyraflock-{self.profile.domain}",
            )
            try:
                await pool.open(wait=True, timeout=4.0)
            except (psycopg.Error, PoolTimeout, PostgresError):
                await self._close_pool(pool)
                raise PostgresUnavailableError("postgres_pool_start_failed") from None
            except BaseException as error:
                await self._close_pool(pool, protected_control_flow=self._has_control_flow(error))
                raise
            self._pool = pool

    async def aclose(self) -> None:
        """关闭本职责连接池，真实关闭收口后才交付取消；业务 Store 不拥有此生命周期。"""
        async with self._lifecycle_lock:
            if self._pool is not None:
                await self._close_pool(self._pool)

    async def _close_pool(
        self, pool: AsyncConnectionPool[_Connection], *, protected_control_flow: bool = False,
    ) -> None:
        """先登记唯一关闭任务再禁用池；真实关闭失败优先，成功后保留所属作用域原控制异常。"""
        async def close() -> BaseException | None:
            try:
                await pool.close()
            except BaseException as error:
                return error
            return None

        cleanup = asyncio.create_task(close())
        if self._pool is pool:
            self._pool = None
        cancellation = None
        try:
            failure = await await_owned_task(cleanup)
        except asyncio.CancelledError as error:
            failure = cleanup.result()
            cancellation = error
        if failure is not None:
            raise failure
        if cancellation is not None and not protected_control_flow:
            raise cancellation

    @asynccontextmanager
    async def transaction(
        self, *, deadline: float | None = None, read_only: bool = False,
    ) -> AsyncIterator[PostgresTransaction]:
        """写事务使用 READ COMMITTED；多查询只读投影使用同一快照，均显式收口。"""
        pool = self._pool
        if pool is None:
            raise PostgresUnavailableError("postgres_pool_not_started")
        remaining = 1.0 if deadline is None else min(1.0, deadline - time.monotonic())
        if not math.isfinite(remaining) or remaining <= 0:
            raise PostgresUnavailableError("postgres_business_deadline_exceeded")
        committing = False
        transaction: PostgresTransaction | None = None
        connection: _Connection | None = None
        budget = asyncio.timeout_at(deadline)
        maintenance = self.profile.purpose in {"maintenance", "migration", "backup"}
        statement_limit_ms, lock_limit_ms = (60000, 5000) if maintenance else (5000, 1000)
        try:
            async with budget, pool.connection(timeout=remaining) as connection, connection.transaction():
                if read_only or self.profile.purpose == "read_only":
                    await connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                await _verify_identity(connection, self.profile)
                if deadline is not None:
                    milliseconds = max(1, min(statement_limit_ms, int((deadline - time.monotonic()) * 1000)))
                    await connection.execute(
                        "SELECT set_config('statement_timeout', %s, true), "
                        "set_config('lock_timeout', %s, true)",
                        (str(milliseconds), str(min(milliseconds, lock_limit_ms))),
                    )
                transaction = PostgresTransaction(
                    connection, deadline=deadline, budget=budget,
                    statement_limit_ms=statement_limit_ms, lock_limit_ms=lock_limit_ms,
                )
                yield transaction
                if transaction._deadline is not None and time.monotonic() >= transaction._deadline:
                    raise PostgresUnavailableError("postgres_business_deadline_exceeded")
                transaction._active = False
                committing = True
        except (PoolTimeout, TooManyRequests):
            raise PostgresUnavailableError("postgres_pool_wait_exceeded") from None
        except psycopg.Error as exc:
            raise _database_error(exc, committing=committing) from None
        except TimeoutError:
            if not budget.expired():
                raise
            if committing:
                if connection is not None:
                    await connection.close()
                raise PostgresCommitOutcomeUnknown("postgres_commit_deadline_outcome_unknown") from None
            raise PostgresUnavailableError("postgres_business_deadline_exceeded") from None
        except asyncio.CancelledError:
            if committing:
                if connection is not None:
                    await connection.close()
                raise PostgresCommitOutcomeUnknown("postgres_commit_cancelled_outcome_unknown") from None
            raise
        finally:
            if transaction is not None:
                transaction._active = False

    async def validate_schema(self, *, domain: str, version: int, fingerprint: str) -> None:
        """核对迁移登记、存储代次与实际结构，不尝试运行时补建或升级。"""
        if domain != self.profile.domain:
            raise PostgresError("postgres_schema_domain_mismatch")
        async with self.transaction(read_only=True) as transaction:
            row = await transaction.fetch_one(SCHEMA_REGISTRATIONS + " WHERE domain=%s", (domain,))
            if row is None or row["catalog_fingerprint"] is None or (
                row["catalog_fingerprint"] != await catalog_fingerprint(transaction, domain)
            ):
                raise PostgresError("postgres_schema_catalog_drift")
        if (
            row["schema_version"], row["schema_fingerprint"], row["storage_generation"]
        ) != (version, fingerprint, self.profile.storage_generation):
            raise PostgresError("postgres_schema_identity_mismatch")

    def pool_statistics(self) -> dict[str, int]:
        """提供脱敏池计数，供等待延迟、泄漏和饱和度监控使用。"""
        return self._pool.get_stats() if self._pool is not None else {}


@asynccontextmanager
async def open_workbench_cluster(
    profile: PostgresProfile, *, owner_password: str, system_id: str | None = None,
    create_database: bool = False, application_database: bool = False,
) -> AsyncIterator[tuple[str, PostgresTransaction]]:
    """仅在容器首装期以 TLS 连接专属集群，交付物理标识和受限时长的事务。

    未登记标识时只能读取新集群。登记后按调用方指定的阶段在默认库建立角色或在工作台库授权。
    建库是唯一必须单独提交的操作，连接或提交失败时由安装器重新读取系统目录对账。
    """
    if (
        (profile.domain, profile.purpose, profile.host, profile.port, profile.dbname, profile.sslmode)
        != ("app_ops", "migration", "db", 5432, "lyraflock", "verify-full")
        or not owner_password or (create_database and application_database)
        or (system_id is None and (create_database or application_database))
    ):
        raise PostgresError("postgres_bootstrap_binding_invalid")
    database = profile.dbname if application_database else "postgres"
    options = _connection_kwargs(profile)
    options.update(user="postgres", password=owner_password, dbname=database, options=(
        "-c search_path=pg_catalog -c statement_timeout=60000 -c lock_timeout=5000 "
        "-c idle_in_transaction_session_timeout=10000 -c log_statement=none -c log_min_error_statement=panic"
    ))
    committing = False
    try:
        async with await psycopg.AsyncConnection.connect(**options) as connection:
            cursor = await connection.execute(
                "SELECT system_identifier::text AS id, current_setting('data_directory') AS directory, "
                "current_database() AS dbname, current_user AS username FROM pg_catalog.pg_control_system()"
            )
            row = await cursor.fetchone()
            if (
                row is None or not isinstance(row["id"], str) or not row["id"].isdigit()
                or row["directory"] != "/var/lib/postgresql/18/docker" or row["dbname"] != database
                or row["username"] != "postgres" or connection.info.server_version // 10000 != 18
                or connection.info.hostaddr != profile.hostaddr or connection.info.port != profile.port
                or (system_id is not None and system_id != row["id"])
            ):
                raise PostgresError("postgres_bootstrap_identity_mismatch")
            if create_database:
                committing = True
                await connection.execute(psycopg.sql.SQL("CREATE DATABASE {} OWNER {}").format(
                    psycopg.sql.Identifier(profile.dbname), psycopg.sql.Identifier(profile.user),
                ))
            async with connection.transaction():
                if system_id is None:
                    await connection.execute("SET TRANSACTION READ ONLY")
                tx = PostgresTransaction(connection, statement_limit_ms=60000, lock_limit_ms=5000)
                try:
                    yield row["id"], tx
                    committing = system_id is not None
                finally:
                    tx._active = False
    except psycopg.Error as error:
        raise _database_error(error, committing=committing) from None


@asynccontextmanager
async def open_installation_transaction(profile: PostgresProfile) -> AsyncIterator[PostgresTransaction]:
    """校验端点与迁移身份；数据库状态和逻辑谱系由安装、授权或恢复调用方核验。"""
    if profile.purpose != "migration":
        raise PostgresError("postgres_migration_role_required")
    committing = False
    connection: _Connection | None = None
    try:
        async with await psycopg.AsyncConnection.connect(**_connection_kwargs(profile)) as connection:
            await _verify_endpoint(connection, profile)
            async with connection.transaction():
                transaction = PostgresTransaction(connection, statement_limit_ms=60000, lock_limit_ms=5000)
                try:
                    yield transaction
                    committing = True
                finally:
                    transaction._active = False
    except psycopg.Error as exc:
        raise _database_error(exc, committing=committing) from None
    except asyncio.CancelledError:
        if committing:
            if connection is not None:
                await connection.close()
            raise PostgresCommitOutcomeUnknown("postgres_migration_commit_outcome_unknown") from None
        raise


class PostgresMaintenanceConnection:
    """专用维护连接拥有自动提交，VACUUM与WAL操作不能混入业务事务。"""

    def __init__(self, connection: _Connection, profile: PostgresProfile, deadline: float) -> None:
        self._connection, self.profile, self.deadline = connection, profile, deadline
        self._active = True

    async def _budget(self) -> None:
        remaining = self.deadline - time.monotonic()
        if not self._active or remaining <= 0:
            raise PostgresUnavailableError("postgres_maintenance_deadline_exceeded")
        milliseconds = max(1, min(60000, int(remaining * 1000)))
        await self._connection.execute(
            "SELECT set_config('statement_timeout',%s,false),set_config('lock_timeout',%s,false)",
            (str(milliseconds), str(min(milliseconds, 5000))),
        )

    async def fetch_all(self, sql: str, params: tuple[object, ...] = ()) -> list[PostgresRow]:
        """只用于固定维护查询，异常中不返回SQL、记录或连接凭据。"""
        try:
            await self._budget()
            cursor = await self._connection.execute(sql, params)
            return await cursor.fetchall()
        except psycopg.Error as error:
            raise _database_error(error) from None

    async def rewrite_table(self, table: str) -> None:
        """只重写本职责schema中的普通表，表名来自真实系统目录并再经标识符校验。"""
        if (self.profile.domain not in {"app_core", "wb_upload", "wb_ocr"}
                or not table.isidentifier() or not table.isascii()):
            raise PostgresError("postgres_maintenance_relation_forbidden")
        try:
            await self._budget()
            await self._connection.execute(psycopg.sql.SQL("VACUUM (FULL, ANALYZE) {}.{}").format(
                psycopg.sql.Identifier(self.profile.domain), psycopg.sql.Identifier(table),
            ))
        except psycopg.Error as error:
            raise _database_error(error, committing=True) from None
        except asyncio.CancelledError:
            await self._connection.close()
            raise PostgresCommitOutcomeUnknown("postgres_maintenance_rewrite_outcome_unknown") from None

    async def checkpoint_and_switch_wal(self, operation_ref: str, identity_digest: str) -> None:
        """生成不含业务内容的WAL记录后切段和checkpoint；是否退休仍必须独立目录回读。"""
        try:
            await self._budget()
            await self._connection.execute("CHECKPOINT")
            cursor = await self._connection.execute(
                "UPDATE app_ops.physical_erasure_runs SET cleanup_revision=cleanup_revision "
                "WHERE domain=%s AND operation_ref=%s AND database_identity_digest=%s",
                (self.profile.domain, operation_ref, identity_digest),
            )
            if cursor.rowcount != 1:
                raise PostgresError("postgres_erasure_fence_missing")
            await self._connection.execute("SELECT pg_catalog.pg_switch_wal()")
            await self._connection.execute("CHECKPOINT")
        except psycopg.Error as error:
            raise _database_error(error, committing=True) from None


@asynccontextmanager
async def open_maintenance_connection(
    profile: PostgresProfile, *, deadline: float,
) -> AsyncIterator[PostgresMaintenanceConnection]:
    """每次维护新建一条短寿命连接，强制维护身份、数据库绑定和固定总截止。"""
    if profile.purpose != "maintenance" or not math.isfinite(deadline) or deadline <= time.monotonic():
        raise PostgresError("postgres_maintenance_binding_invalid")
    wrapper: PostgresMaintenanceConnection | None = None
    try:
        async with asyncio.timeout_at(deadline):
            async with await psycopg.AsyncConnection.connect(**_connection_kwargs(profile)) as connection:
                await _verify_endpoint(connection, profile)
                await _verify_identity(connection, profile)
                wrapper = PostgresMaintenanceConnection(connection, profile, deadline)
                yield wrapper
    except psycopg.Error as error:
        raise _database_error(error) from None
    except TimeoutError:
        raise PostgresUnavailableError("postgres_maintenance_deadline_exceeded") from None
    finally:
        if wrapper is not None:
            wrapper._active = False


__all__ = [
    "PostgresDatabase", "PostgresRow", "PostgresTransaction", "open_installation_transaction",
    "PostgresMaintenanceConnection", "open_maintenance_connection", "initialize_loopback_cluster",
    "open_workbench_cluster",
]
