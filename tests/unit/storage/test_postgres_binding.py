"""验证数据库实例绑定、凭据隔离和无损 UTC 微秒合同。"""

import asyncio
import json
import os
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent_contracts.deployment.postgres_roles import ApplicationPostgresPurpose
from app.infrastructure.postgres import (
    PostgresDatabase,
    PostgresError,
    PostgresProfile,
    datetime_from_microseconds,
    parse_postgres_profile,
    utc_microseconds,
)
from app.infrastructure.postgres.contracts import PostgresDomain


@pytest.fixture
def profile() -> PostgresProfile:
    """合成实例凭据只供无网络合同验证，禁止复用真实安装 Secret。"""
    return PostgresProfile(
        instance_id="postgres-test-instance",
        database_id="database_test",
        storage_generation="generation_postgres_test",
        domain="app_core",
        host="localhost",
        hostaddr="127.0.0.1",
        port=5432,
        dbname="application_test",
        user="app_core_runtime",
        password="synthetic-secret-only",
        sslmode="disable",
    )


def test_profile_redacts_password_and_limits_each_domain(profile: PostgresProfile) -> None:
    """日志表示不含口令，任何职责都不能扩大其固定连接预算。"""
    assert profile.password not in repr(profile)
    limits: tuple[tuple[PostgresDomain, int], ...] = (
        ("app_core", 8), ("wb_identity", 2), ("wb_upload", 2), ("wb_ocr", 2),
    )
    for domain, limit in limits:
        candidate = replace(profile, domain=domain, max_size=None)
        assert candidate.max_size == limit
        with pytest.raises(ValueError, match="职责预算"):
            replace(candidate, max_size=limit + 1)
    for field_name, value in (
        ("port", 5432.5), ("port", 5432.0), ("max_size", 1.5), ("max_size", 1.0),
        ("host", ["localhost"]), ("hostaddr", 2130706433),
        ("password", [profile.password]), ("sslrootcert", 1.0),
    ):
        values = asdict(profile)
        values[field_name] = value
        with pytest.raises(ValueError):
            PostgresProfile(**values)


@pytest.mark.parametrize(("server_version", "purpose", "defect", "error_code"), (
    (180_005, "runtime", None, None),
    (180_006, "runtime", None, None),
    (170_006, "runtime", None, "postgres_endpoint_identity_mismatch"),
    (190_000, "runtime", None, "postgres_endpoint_identity_mismatch"),
    (180_006, "runtime", "host", "postgres_endpoint_identity_mismatch"),
    (180_006, "runtime", "privilege", "postgres_runtime_role_overprivileged"),
    (180_006, "runtime", "membership", "postgres_runtime_role_overprivileged"),
    (180_006, "read_only", "membership", "postgres_runtime_role_overprivileged"),
    (180_006, "backup", None, None),
    (180_006, "backup", "membership", "postgres_backup_role_invalid"),
    (180_006, "maintenance", "membership", None),
))
def test_endpoint_accepts_supported_major_without_relaxing_route_or_role(
    profile: PostgresProfile, server_version: int, purpose: ApplicationPostgresPurpose,
    defect: str | None, error_code: str | None,
) -> None:
    """补丁版本不改变目录支持条件；端点、角色属性与成员关系按连接用途核验。"""
    from app.infrastructure.postgres.connection import _verify_endpoint

    profile = replace(profile, purpose=purpose)
    row = {"dbname": profile.dbname, "role": profile.user,
           "rolsuper": defect == "privilege", "rolcreatedb": False, "rolcreaterole": False,
           "rolreplication": purpose == "backup", "rolbypassrls": False, "has_memberships": defect == "membership"}
    observed = SimpleNamespace(
        info=SimpleNamespace(
            hostaddr="127.0.0.2" if defect == "host" else profile.hostaddr,
            port=profile.port, server_version=server_version,
        ),
        execute=AsyncMock(return_value=SimpleNamespace(fetchone=AsyncMock(return_value=row))),
    )
    if error_code is None:
        asyncio.run(_verify_endpoint(cast(Any, observed), profile))
    else:
        with pytest.raises(PostgresError, match=error_code):
            asyncio.run(_verify_endpoint(cast(Any, observed), profile))


def test_time_round_trip_preserves_microseconds_and_timezone() -> None:
    """包含纪元前、非 UTC 和远期时间，避免浮点 timestamp 损失微秒。"""
    for value in (
        datetime(1969, 12, 31, 23, 59, 59, 999999, tzinfo=UTC),
        datetime(2026, 10, 25, 12, 34, 56, 123457, tzinfo=timezone(timedelta(hours=8))),
        datetime(2400, 1, 1, 0, 0, 0, 999999, tzinfo=UTC),
    ):
        assert datetime_from_microseconds(utc_microseconds(value)) == value.astimezone(UTC)
    with pytest.raises(ValueError, match="带时区"):
        utc_microseconds(datetime(2026, 10, 25))
    with pytest.raises(ValueError, match="整数微秒"):
        datetime_from_microseconds(True)


def test_secret_construction_defers_io_and_rejects_unloaded_identity(tmp_path: Path) -> None:
    """缺失 Secret 不触发构造 I/O，启动前也不能假定已认证端点。"""
    database = PostgresDatabase.from_secret(
        tmp_path / "missing-secret.json",
        domain="app_core",
        storage_generation="generation_postgres_test",
    )
    with pytest.raises(PostgresError, match="profile_not_loaded"):
        _ = database.profile
    assert database.pool_statistics() == {}


@pytest.mark.parametrize("phase", ("close", "start", "close_failure", "body"))
def test_pool_cleanup_finishes_before_delivering_cancellation(
    profile: PostgresProfile, monkeypatch: pytest.MonkeyPatch, phase: str,
) -> None:
    """真实零连接池须完成关闭；启动及使用中的原控制、关闭完整失败均保留对象与 cause。"""
    from app.infrastructure.postgres import connection

    for name in tuple(os.environ):
        if name.startswith("PG"):
            monkeypatch.delenv(name)

    async def scenario() -> None:
        closing, release = asyncio.Event(), asyncio.Event()
        operation_failure = BaseExceptionGroup("operation_failed", [
            ValueError("ordinary"), BaseExceptionGroup("control", [asyncio.CancelledError("original_operation")]),
        ])
        close_failure = BaseExceptionGroup("close_failed", [
            OSError("ordinary_close"), BaseExceptionGroup("control", [KeyboardInterrupt("close_control")]),
        ])
        operation_cause, close_cause = ValueError("operation_cause"), ValueError("close_cause")
        pools: list[AsyncConnectionPool[psycopg.AsyncConnection[dict[str, Any]]]] = []
        close_calls: list[bool] = []

        class Pool(AsyncConnectionPool[psycopg.AsyncConnection[dict[str, Any]]]):
            def __init__(self, **configuration: Any) -> None:
                # 仅将最小连接数置零；真实调度、生命周期锁与关闭均保留，不连接外部数据库。
                configuration.update(min_size=0, max_size=1)
                super().__init__(**configuration)
                pools.append(self)

            async def open(self, wait: bool = False, timeout: float = 30.0) -> None:
                await super().open(wait=False)
                if phase == "start":
                    raise operation_failure from operation_cause

            async def close(self, timeout: float = 5.0) -> None:
                close_calls.append(True)
                closing.set()
                await release.wait()
                await super().close(timeout)
                if phase == "close_failure":
                    raise close_failure from close_cause

        monkeypatch.setattr(connection, "AsyncConnectionPool", Pool)
        database = PostgresDatabase(profile)

        async def observe() -> BaseException:
            try:
                if phase == "body":
                    async with database:
                        raise operation_failure from operation_cause
                else:
                    await database.astart()
                    await database.aclose()
            except BaseException as error:
                return error
            raise AssertionError("cancelled lifecycle returned success")

        task = asyncio.create_task(observe())
        try:
            await asyncio.wait_for(closing.wait(), 1)
            pool, = pools
            workers, scheduler = tuple(pool._workers), pool._sched_runner
            assert workers and scheduler is not None
            task.cancel("first_close_cancel")
            await asyncio.sleep(0)
            task.cancel("second_close_cancel")
            await asyncio.sleep(0)
            still_owned = not task.done()
            release.set()
            delivered = await task
            assert still_owned
            assert pool.closed and all(worker.done() for worker in workers) and scheduler.done()
            assert database.pool_statistics() == {} and close_calls == [True]
            if phase in {"start", "body"}:
                assert delivered is operation_failure and delivered.__cause__ is operation_cause
            elif phase == "close_failure":
                assert delivered is close_failure and delivered.__cause__ is close_cause
            else:
                assert isinstance(delivered, asyncio.CancelledError)
                assert delivered.args == ("first_close_cancel",)
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            for pool in pools:
                await AsyncConnectionPool.close(pool)

    asyncio.run(scenario())


def test_secret_loading_rejects_duplicate_and_unknown_fields(
    tmp_path: Path, prevalidated_windows_private_acl: object,
) -> None:
    """同名覆盖和额外 libpq 参数都不能绕过固定配置字段。"""
    from app.infrastructure.postgres import load_postgres_profile

    candidate = tmp_path / "secret.json"
    candidate.write_text('{"format":"lyraflock-application-postgres-v1","format":"unexpected"}', encoding="utf-8")
    candidate.chmod(0o600)
    with pytest.raises(ValueError, match="Secret 结构"):
        load_postgres_profile(candidate)


@pytest.mark.parametrize(
    "defect",
    (
        "duplicate", "unknown", "missing", "format", "encoding", "identity", "purpose",
        "fractional_port", "float_port", "fractional_pool", "float_pool", "non_finite", "overflow",
        "host_type", "hostaddr_type", "password_type", "sslrootcert_type",
    ),
)
def test_profile_bytes_parser_rejects_malformed_private_input(profile: PostgresProfile, defect: str) -> None:
    """宿主已验证文件所有权后仍执行完整解析，错误不携带私密字节。"""
    document = {"format": "lyraflock-application-postgres-v1", **asdict(profile)}
    if defect == "unknown":
        document["service"] = "unapproved"
    elif defect == "missing":
        del document["instance_id"]
    elif defect == "format":
        document["format"] = "unexpected"
    elif defect == "identity":
        document["instance_id"] = "invalid identity"
    elif defect == "purpose":
        document["purpose"] = "superuser"
    elif defect == "fractional_port":
        document["port"] = 5432.5
    elif defect == "float_port":
        document["port"] = 5432.0
    elif defect == "fractional_pool":
        document["max_size"] = 1.5
    elif defect == "float_pool":
        document["max_size"] = 1.0
    elif defect == "non_finite":
        document["sslrootcert"] = float("nan")
    elif defect == "host_type":
        document["host"] = ["localhost"]
    elif defect == "hostaddr_type":
        document["hostaddr"] = 2130706433
    elif defect == "password_type":
        document["password"] = [profile.password]
    elif defect == "sslrootcert_type":
        document["sslrootcert"] = 1.0
    raw = json.dumps(document).encode()
    if defect == "duplicate":
        raw = raw[:-1] + b',"format":"lyraflock-application-postgres-v1"}'
    elif defect == "encoding":
        raw += b"\xff"
    elif defect == "overflow":
        raw = raw.replace(b'"sslrootcert": ""', b'"sslrootcert": 1e309')
    with pytest.raises(ValueError, match="Secret 结构") as error:
        parse_postgres_profile(raw)
    assert profile.password not in str(error.value)


def test_profile_bytes_parser_preserves_valid_contract(profile: PostgresProfile) -> None:
    """唯一解析器保留所有已验证实例绑定和值，不隐式应用环境默认。"""
    assert (
        parse_postgres_profile(json.dumps({"format": "lyraflock-application-postgres-v1", **asdict(profile)}).encode())
        == profile
    )
