"""验证 PostgreSQL 文件 Secret 与连接边界不会被调用现场扩展。"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import traceback
from pathlib import Path
from typing import cast

import psycopg
import pytest

import knowledge_base.adapters.postgres.connection as postgres
import knowledge_base.adapters.postgres.credentials as postgres_credentials
from knowledge_base.adapters.postgres.connection import open_postgres_transaction_connection
from knowledge_base.adapters.postgres.contract import (
    POSTGRES_CONNECTION_POLICY_V1,
    PostgresConnectionError,
    PostgresCredentialError,
    PostgresCredentialProfileV1,
    PostgresStatementExecutionError,
    PostgresStatementRejectedError,
)
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)

_HOST = "kb-postgres"
_HOSTADDR = "172.30.1.50"
_PASSWORD = "secret-value-that-is-at-least-32-bytes"


class _ConnectionInfo:
    """模拟 psycopg 建连后只读取得的 conninfo 与 ParameterStatus。"""

    def __init__(self, **overrides: object) -> None:
        self.user = str(overrides.get("user", "kb_control_service"))
        self.dbname = str(overrides.get("dbname", "knowledge_base"))
        self.host = str(overrides.get("host", _HOST))
        self.hostaddr = str(overrides.get("hostaddr", _HOSTADDR))
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        self.port = cast(int, overrides.get("port", 5432))
        self.options = str(overrides.get("options", POSTGRES_CONNECTION_POLICY_V1.session_options))
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        self.server_version = cast(int, overrides.get("server_version", 180_006))
        self._parameters = {
            "application_name": POSTGRES_CONNECTION_POLICY_V1.application_name,
            "channel_binding": "disable",
            "client_encoding": "UTF8",
            "connect_timeout": "5",
            "dbname": "knowledge_base",
            "host": _HOST,
            "hostaddr": _HOSTADDR,
            "max_protocol_version": "3.0",
            "min_protocol_version": "3.0",
            "options": POSTGRES_CONNECTION_POLICY_V1.session_options,
            "require_auth": "scram-sha-256",
            "sslcertmode": "disable",
            "sslmode": "disable",
            "sslsni": "0",
            "target_session_attrs": "read-write",
            "user": "kb_control_service",
        }
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        self._parameters.update(cast(dict[str, str], overrides.get("parameters", {})))
        self._statuses = {
            "client_encoding": "UTF8",
            "DateStyle": "ISO, YMD",
            "integer_datetimes": "on",
            "is_superuser": "off",
            "server_encoding": "UTF8",
            "session_authorization": "kb_control_service",
            "standard_conforming_strings": "on",
            "TimeZone": "UTC",
        }
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        self._statuses.update(cast(dict[str, str], overrides.get("statuses", {})))

    def get_parameters(self) -> dict[str, str]:
        """返回模拟的 libpq 非默认参数。"""

        return dict(self._parameters)

    def parameter_status(self, parameter_name: str) -> str | None:
        """返回模拟的服务端启动参数。"""

        return self._statuses.get(parameter_name)


def _credential_document(
    *,
    user: str = "kb_control_service",
    host: str = _HOST,
    sslmode: str = "disable",
    connect_timeout: int = 5,
) -> str:
    """构造严格七字段凭据文件内容。"""

    return json.dumps(
        {
            "connect_timeout": connect_timeout,
            "dbname": "knowledge_base",
            "host": host,
            "password": _PASSWORD,
            "port": 5432,
            "sslmode": sslmode,
            "user": user,
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def test_exact_connection_file_identity_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """七字段、固定读取服务、固定上游、五秒和明文隔离网身份可形成连接参数。"""

    monkeypatch.setattr(
        postgres_credentials,
        "_read_stable_secret",
        lambda path: _credential_document(),
    )
    credentials = postgres_credentials._load_connection_file(
        Path("/fixed/secret"),
        expected_user="kb_control_service",
    )
    assert credentials.user == "kb_control_service"
    assert credentials.host == _HOST
    assert credentials.connect_timeout == 5


def test_fixed_conninfo_explicitly_locks_route_session_and_authentication() -> None:
    """同步与异步共用的 conninfo 必须显式固定可安全表达的全部关键参数。"""

    credentials = postgres_credentials._PostgresConnectionFileV1(
        user="kb_control_service",
        password=_PASSWORD,
        host=_HOST,
        connect_timeout=5,
    )
    parameters = psycopg.conninfo.conninfo_to_dict(postgres._fixed_conninfo(credentials, hostaddr=_HOSTADDR))
    assert parameters == {
        "application_name": "lyraflock-kb-schema-1",
        "channel_binding": "disable",
        "client_encoding": "UTF8",
        "connect_timeout": "5",
        "dbname": "knowledge_base",
        "gssdelegation": "0",
        "gssencmode": "disable",
        "host": _HOST,
        "hostaddr": _HOSTADDR,
        "load_balance_hosts": "disable",
        "max_protocol_version": "3.0",
        "min_protocol_version": "3.0",
        "options": POSTGRES_CONNECTION_POLICY_V1.session_options,
        "password": _PASSWORD,
        "port": "5432",
        "require_auth": "scram-sha-256",
        "sslcertmode": "disable",
        "sslcompression": "0",
        "sslmode": "disable",
        "sslnegotiation": "postgres",
        "sslsni": "0",
        "target_session_attrs": "read-write",
        "user": "kb_control_service",
    }


@pytest.mark.parametrize(
    ("profile", "expected_hostaddr"),
    (
        (KnowledgeServiceEndpointProfileV1.PRODUCTION, "172.30.1.50"),
        (KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION, "172.28.241.50"),
    ),
)
def test_sync_connection_uses_only_closed_profile_address_without_dns(
    monkeypatch: pytest.MonkeyPatch,
    profile: KnowledgeServiceEndpointProfileV1,
    expected_hostaddr: str,
) -> None:
    """固定数值地址直接进入 libpq；名称解析失效或被改写不影响闭集路由。"""

    binding = postgres_credentials._CREDENTIAL_BINDINGS[PostgresCredentialProfileV1.CONTROL_SERVICE]
    credentials = postgres_credentials._PostgresConnectionFileV1(
        user="kb_control_service", password=_PASSWORD, host=_HOST, connect_timeout=5,
    )
    monkeypatch.setattr(postgres, "_credentials_for_profile", lambda _profile: (binding, credentials))
    for name in postgres._LIBPQ_ENVIRONMENT_VARIABLES:
        monkeypatch.delenv(name, raising=False)

    def _unexpected_dns(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("固定 hostaddr 不应查询 DNS")

    monkeypatch.setattr(socket, "getaddrinfo", _unexpected_dns)

    class _Connection:
        autocommit = False

        def __init__(self) -> None:
            self.info = _ConnectionInfo(
                hostaddr=expected_hostaddr, parameters={"hostaddr": expected_hostaddr},
            )
            self.closed = False

        def close(self) -> None:
            self.closed = True

    connection = _Connection()
    observed: list[dict[str, str | int | None]] = []

    def _connect(conninfo: str, **_kwargs: object) -> _Connection:
        observed.append(psycopg.conninfo.conninfo_to_dict(conninfo))
        return connection

    monkeypatch.setattr(psycopg, "connect", _connect)
    endpoints = KnowledgeServiceEndpointsV1(profile)
    with open_postgres_transaction_connection(
        PostgresCredentialProfileV1.CONTROL_SERVICE, endpoints=endpoints,
    ) as opened:
        assert id(opened) == id(connection)
    assert connection.closed
    assert len(observed) == 1
    assert observed[0]["host"] == _HOST
    assert observed[0]["hostaddr"] == expected_hostaddr
    assert observed[0]["port"] == "5432"


def test_async_connection_uses_closed_profile_address_without_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """异步查询读取也仅从隔离联调 profile 取得数值地址，不退回系统解析。"""

    binding = postgres_credentials._CREDENTIAL_BINDINGS[PostgresCredentialProfileV1.QUERY_READER]
    credentials = postgres_credentials._PostgresConnectionFileV1(
        user="kb_query_reader", password=_PASSWORD, host=_HOST, connect_timeout=5,
    )
    monkeypatch.setattr(postgres, "_credentials_for_profile", lambda _profile: (binding, credentials))
    for name in postgres._LIBPQ_ENVIRONMENT_VARIABLES:
        monkeypatch.delenv(name, raising=False)

    def _unexpected_dns(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("固定 hostaddr 不应查询 DNS")

    monkeypatch.setattr(socket, "getaddrinfo", _unexpected_dns)
    expected = "172.28.241.50"

    class _AsyncConnection:
        autocommit = False

        def __init__(self) -> None:
            self.info = _ConnectionInfo(
                user="kb_query_reader", hostaddr=expected,
                parameters={"user": "kb_query_reader", "hostaddr": expected},
                statuses={"session_authorization": "kb_query_reader"},
            )
            self.closed = False

        async def close(self) -> None:
            self.closed = True

    connection = _AsyncConnection()
    observed: list[dict[str, str | int | None]] = []

    async def _connect(conninfo: str, **_kwargs: object) -> _AsyncConnection:
        observed.append(psycopg.conninfo.conninfo_to_dict(conninfo))
        return connection

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", _connect)

    async def _exercise() -> None:
        async with postgres.open_postgres_async_transaction_connection(
            PostgresCredentialProfileV1.QUERY_READER,
            endpoints=KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION),
        ) as opened:
            assert id(opened) == id(connection)

    asyncio.run(_exercise())
    assert connection.closed
    assert len(observed) == 1
    assert observed[0]["host"] == _HOST
    assert observed[0]["hostaddr"] == expected


def test_wrong_server_address_is_rejected_after_fixed_route(monkeypatch: pytest.MonkeyPatch) -> None:
    """即便驱动返回连接，回读地址与闭集 profile 不符仍不得交付事务。"""

    binding = postgres_credentials._CREDENTIAL_BINDINGS[PostgresCredentialProfileV1.CONTROL_SERVICE]
    credentials = postgres_credentials._PostgresConnectionFileV1(
        user="kb_control_service", password=_PASSWORD, host=_HOST, connect_timeout=5,
    )
    monkeypatch.setattr(postgres, "_credentials_for_profile", lambda _profile: (binding, credentials))
    for name in postgres._LIBPQ_ENVIRONMENT_VARIABLES:
        monkeypatch.delenv(name, raising=False)

    class _Connection:
        autocommit = False
        info = _ConnectionInfo(hostaddr="172.30.1.99")

        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    connection = _Connection()
    monkeypatch.setattr(psycopg, "connect", lambda *_args, **_kwargs: connection)
    with (
        pytest.raises(PostgresConnectionError, match="连接身份"),
        open_postgres_transaction_connection(PostgresCredentialProfileV1.CONTROL_SERVICE),
    ):
        pytest.fail("错误服务端身份不得交付")
    assert connection.closed


def test_unregistered_endpoint_cannot_supply_a_database_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """调用方不能借普通对象注入任意地址，拒绝发生在驱动建连之前。"""

    binding = postgres_credentials._CREDENTIAL_BINDINGS[PostgresCredentialProfileV1.CONTROL_SERVICE]
    credentials = postgres_credentials._PostgresConnectionFileV1(
        user="kb_control_service", password=_PASSWORD, host=_HOST, connect_timeout=5,
    )
    monkeypatch.setattr(postgres, "_credentials_for_profile", lambda _profile: (binding, credentials))
    for name in postgres._LIBPQ_ENVIRONMENT_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    driver_called = False

    def _unexpected_connect(*_args: object, **_kwargs: object) -> None:
        nonlocal driver_called
        driver_called = True

    monkeypatch.setattr(psycopg, "connect", _unexpected_connect)
    with (
        pytest.raises(PostgresConnectionError, match="服务端点不在冻结集合"),
        open_postgres_transaction_connection(
            PostgresCredentialProfileV1.CONTROL_SERVICE,
            # 负向类型测试：绕过静态类型以验证运行时拒绝未登记端点。
            endpoints=cast(KnowledgeServiceEndpointsV1, object()),
        ),
    ):
        pytest.fail("未登记端点不得交付连接")
    assert not driver_called


def test_nonempty_libpq_environment_is_rejected_before_driver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """hostaddr、service、options、SSL 等环境污染不能进入建连阶段。"""

    binding = postgres_credentials._CREDENTIAL_BINDINGS[PostgresCredentialProfileV1.CONTROL_SERVICE]
    credentials = postgres_credentials._PostgresConnectionFileV1(
        user="kb_control_service",
        password=_PASSWORD,
        host=_HOST,
        connect_timeout=5,
    )
    monkeypatch.setattr(
        postgres,
        "_credentials_for_profile",
        lambda profile: (binding, credentials),
    )
    for name in postgres._LIBPQ_ENVIRONMENT_VARIABLES:
        monkeypatch.setenv(name, "attacker-controlled")
    driver_called = False

    def _unexpected_connect(*values: object, **keywords: object) -> None:
        nonlocal driver_called
        del values, keywords
        driver_called = True

    monkeypatch.setattr(psycopg, "connect", _unexpected_connect)
    with (
        pytest.raises(PostgresConnectionError, match="环境连接入口"),
        open_postgres_transaction_connection(PostgresCredentialProfileV1.CONTROL_SERVICE),
    ):
        pass
    assert driver_called is False


@pytest.mark.parametrize(
    "variable_name",
    (
        "PGHOSTADDR",
        "PGOPTIONS",
        "PGSERVICE",
        "PGSERVICEFILE",
        "PGSYSCONFDIR",
        "PGSSLCERT",
        "PGSSLKEY",
        "PGSSLMODE",
        "PGSSLROOTCERT",
    ),
)
def test_each_security_critical_libpq_environment_entry_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    variable_name: str,
) -> None:
    """路由、启动选项、service 与 SSL 任一不合格都必须独立拒绝连接。"""

    for known_name in postgres._LIBPQ_ENVIRONMENT_VARIABLES:
        monkeypatch.delenv(known_name, raising=False)
    monkeypatch.setenv(variable_name, "attacker-controlled")

    with pytest.raises(PostgresConnectionError, match="环境连接入口"):
        postgres._reject_libpq_environment_overrides()


@pytest.mark.parametrize(
    ("host", "sslmode", "error_fragment"),
    (
        ("other-postgres", "disable", "主机"),
        (_HOST, "require", "传输模式"),
        (_HOST, "verify-full", "传输模式"),
    ),
)
def test_connection_file_cannot_choose_another_host_or_transport(
    monkeypatch: pytest.MonkeyPatch,
    host: str,
    sslmode: str,
    error_fragment: str,
) -> None:
    """即使文件本身格式合法，也不能自选上游或 TLS 模式。"""

    monkeypatch.setattr(
        postgres_credentials,
        "_read_stable_secret",
        lambda path: _credential_document(host=host, sslmode=sslmode),
    )
    with pytest.raises(PostgresCredentialError, match=error_fragment):
        postgres_credentials._load_connection_file(
            Path("/fixed/secret"),
            expected_user="kb_control_service",
        )


@pytest.mark.parametrize("connect_timeout", (4, 6))
def test_connection_file_requires_exact_initialized_connect_timeout(
    monkeypatch: pytest.MonkeyPatch,
    connect_timeout: int,
) -> None:
    """运行 adapter 必须逐字沿用初始化器写入的五秒超时。"""

    monkeypatch.setattr(
        postgres_credentials,
        "_read_stable_secret",
        lambda path: _credential_document(connect_timeout=connect_timeout),
    )
    with pytest.raises(PostgresCredentialError, match="初始化身份"):
        postgres_credentials._load_connection_file(
            Path("/fixed/secret"),
            expected_user="kb_control_service",
        )


@pytest.mark.parametrize(
    ("field", "value"),
    (("user", "kb_migrator"), ("dbname", "postgres"), ("port", 5433)),
)
def test_connection_file_rejects_consumer_database_or_port_mismatch(
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    value: object,
) -> None:
    """角色、数据库与端口均由 profile/拓扑固定，不能由 Secret 改选。"""

    document = json.loads(_credential_document())
    document[field] = value
    monkeypatch.setattr(
        postgres_credentials,
        "_read_stable_secret",
        lambda path: json.dumps(document, separators=(",", ":"), sort_keys=True),
    )
    with pytest.raises(PostgresCredentialError):
        postgres_credentials._load_connection_file(
            Path("/fixed/secret"),
            expected_user="kb_control_service",
        )


def test_connection_file_rejects_duplicate_field_without_echoing_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重复 JSON 键失败信息不得包含路径、主机或密码原文。"""

    payload = _credential_document().replace(
        '"user":"kb_control_service"',
        '"user":"kb_control_service","user":"kb_control_service"',
    )
    monkeypatch.setattr(postgres_credentials, "_read_stable_secret", lambda path: payload)
    with pytest.raises(PostgresCredentialError) as caught:
        postgres_credentials._load_connection_file(
            Path("/sensitive/credential"),
            expected_user="kb_control_service",
        )
    rendered = "".join(traceback.format_exception(caught.value))
    assert _PASSWORD not in rendered
    assert "/sensitive/credential" not in rendered
    assert _HOST not in rendered


@pytest.mark.parametrize(("driver_error", "boundary_error", "sqlstate"), [
    (psycopg.OperationalError, PostgresConnectionError, None),
    (psycopg.errors.ConnectionFailure, PostgresConnectionError, "08006"),
    (psycopg.errors.InvalidPassword, PostgresConnectionError, "28P01"),
    (psycopg.errors.AmbiguousFunction, PostgresStatementExecutionError, "42725"),
    (psycopg.errors.DeadlockDetected, PostgresStatementExecutionError, "40P01"),
])
def test_driver_error_is_replaced_without_cause_or_connection_values(
    monkeypatch: pytest.MonkeyPatch,
    driver_error: type[psycopg.Error], boundary_error: type[RuntimeError], sqlstate: str | None,
) -> None:
    """真实驱动类别区分连接与语句故障；含 Secret 的原始诊断不能进入 traceback。"""

    binding = postgres_credentials._CREDENTIAL_BINDINGS[PostgresCredentialProfileV1.CONTROL_SERVICE]
    credentials = postgres_credentials._PostgresConnectionFileV1(
        user="kb_control_service",
        password=_PASSWORD,
        host=_HOST,
        connect_timeout=5,
    )
    monkeypatch.setattr(
        postgres,
        "_credentials_for_profile",
        lambda profile: (binding, credentials),
    )
    def _fail_connect(*values: object, **keywords: object) -> None:
        del values, keywords
        raise driver_error(f"password={_PASSWORD} host={_HOST} path=/run/secrets/private")

    monkeypatch.setattr(psycopg, "connect", _fail_connect)
    with (
        pytest.raises(boundary_error) as caught,
        open_postgres_transaction_connection(
            PostgresCredentialProfileV1.CONTROL_SERVICE,
        ),
    ):
        pass
    rendered = "".join(traceback.format_exception(caught.value))
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ is True
    assert _PASSWORD not in rendered
    assert _HOST not in rendered
    assert "/run/secrets/private" not in rendered
    if isinstance(caught.value, PostgresStatementExecutionError):
        assert caught.value.sqlstate == sqlstate
        assert not isinstance(caught.value, PostgresConnectionError)
    else:
        assert isinstance(caught.value, PostgresConnectionError)
        assert caught.value.retryable is (sqlstate != "28P01")


@pytest.mark.parametrize(("schema", "constraint", "expected"), [
    ("kb_control", "space_active_private_mapping_unique", PostgresStatementRejectedError),
    ("kb_control", "space_active_public_mapping_unique", PostgresStatementRejectedError),
    ("other", "space_active_private_mapping_unique", PostgresStatementExecutionError),
    ("kb_control", "unrelated_unique", PostgresStatementExecutionError),
])
def test_space_mapping_conflict_preserves_database_uniqueness_and_safe_reason(
    schema: str, constraint: str, expected: type[RuntimeError],
) -> None:
    """空间重复创建是明确业务冲突；未知约束不能被归为可重试的空间状态。"""
    error = psycopg.errors.UniqueViolation("private value", info={
        ord("s"): schema.encode(), ord("t"): b"space_registry", ord("n"): constraint.encode(),
    })
    with pytest.raises(expected) as caught:
        postgres._raise_sanitized_postgres_error(error)
    if isinstance(caught.value, PostgresStatementRejectedError):
        assert caught.value.failure_code == "space_mapping_conflict"
    assert "private value" not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize(("message", "expected"), [
    ("build_selected_source_changed", PostgresStatementRejectedError),
    ("management_access_denied", PostgresStatementRejectedError),
    ("management_access_context_invalid", PostgresStatementExecutionError),
    ("unregistered_statement_failure", PostgresStatementExecutionError),
])
def test_known_business_rejections_keep_safe_reasons(
    message: str, expected: type[RuntimeError],
) -> None:
    """来源变化和权限拒绝保留业务码；损坏的服务端身份及未知 P0001 仍是执行故障。"""
    error = psycopg.errors.RaiseException(message)
    with pytest.raises(expected) as caught:
        postgres._raise_sanitized_postgres_error(error)
    if isinstance(caught.value, PostgresStatementRejectedError):
        assert caught.value.failure_code == message
    else:
        assert isinstance(caught.value, PostgresStatementExecutionError)
        assert caught.value.sqlstate == "P0001"
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ is True


def test_only_frozen_statement_failure_code_crosses_driver_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """幂等冲突保留业务原因，同时仍抑制 psycopg 异常链。"""

    binding = postgres_credentials._CREDENTIAL_BINDINGS[PostgresCredentialProfileV1.CONTROL_SERVICE]
    credentials = postgres_credentials._PostgresConnectionFileV1(
        user="kb_control_service",
        password=_PASSWORD,
        host=_HOST,
        connect_timeout=5,
    )
    monkeypatch.setattr(
        postgres,
        "_credentials_for_profile",
        lambda profile: (binding, credentials),
    )
    def _reject_connect(*values: object, **keywords: object) -> None:
        del values, keywords
        raise psycopg.errors.RaiseException("request_digest_conflict")

    monkeypatch.setattr(psycopg, "connect", _reject_connect)
    with (
        pytest.raises(PostgresStatementRejectedError) as caught,
        open_postgres_transaction_connection(
            PostgresCredentialProfileV1.CONTROL_SERVICE,
        ),
    ):
        pass
    assert caught.value.failure_code == "request_digest_conflict"
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ is True


@pytest.mark.parametrize(
    ("overrides", "autocommit"),
    (
        ({"user": "other_role"}, False),
        ({"dbname": "postgres"}, False),
        ({"host": "other-postgres"}, False),
        ({"hostaddr": "172.28.241.99"}, False),
        ({"port": 5433}, False),
        ({"options": "-csearch_path=public"}, False),
        ({"server_version": 170_006}, False),
        ({"server_version": 190_000}, False),
        ({"parameters": {"service": "attacker"}}, False),
        ({"parameters": {"sslmode": "require"}}, False),
        ({"statuses": {"TimeZone": "Asia/Shanghai"}}, False),
        ({"statuses": {"is_superuser": "on"}}, False),
        ({"statuses": {"session_authorization": "kb_migrator"}}, False),
        ({}, True),
    ),
)
def test_server_readback_cannot_expand_fixed_database_topology(
    overrides: dict[str, object],
    autocommit: bool,
) -> None:
    """conninfo、ParameterStatus、服务端版本和事务模式任一值不一致均失败关闭。"""

    binding = postgres_credentials._CREDENTIAL_BINDINGS[PostgresCredentialProfileV1.CONTROL_SERVICE]
    with pytest.raises(PostgresConnectionError):
        postgres._validate_server_identity(
            connection_info=_ConnectionInfo(**overrides),
            expected_hostaddr=_HOSTADDR,
            binding=binding,
            autocommit=autocommit,
        )


@pytest.mark.parametrize("server_version", (180_005, 180_006))
def test_exact_connection_and_server_readbacks_are_accepted(server_version: int) -> None:
    """完整连接与会话身份一致且主版本受支持时交付连接，补丁号不充当镜像证明。"""

    binding = postgres_credentials._CREDENTIAL_BINDINGS[PostgresCredentialProfileV1.CONTROL_SERVICE]
    postgres._validate_server_identity(
        connection_info=_ConnectionInfo(server_version=server_version),
        expected_hostaddr=_HOSTADDR,
        binding=binding,
        autocommit=False,
    )


pytestmark_posix = pytest.mark.skipif(
    not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "geteuid"),
    reason="固定文件 Secret 只在目标 POSIX 平台执行",
)


@pytestmark_posix
def test_stable_secret_accepts_only_current_owner_0400_regular_file(tmp_path: Path) -> None:
    """目标平台上的合法 Secret 必须由当前有效 UID 独占所有。"""

    path = tmp_path / "postgres.json"
    path.write_text(_credential_document(), encoding="utf-8")
    path.chmod(0o400)
    assert postgres_credentials._read_stable_secret(path) == _credential_document()


@pytestmark_posix
def test_stable_secret_rejects_hardlink_and_owner_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """nlink 或 st_uid 任一值不一致都不能借进程权限读取。"""

    path = tmp_path / "postgres.json"
    hardlink = tmp_path / "postgres-hardlink.json"
    path.write_text(_credential_document(), encoding="utf-8")
    path.chmod(0o400)
    os.link(path, hardlink)
    with pytest.raises(PostgresCredentialError, match="单链接"):
        postgres_credentials._read_stable_secret(path)
    hardlink.unlink()
    actual_uid = os.stat(path, follow_symlinks=False).st_uid
    monkeypatch.setattr(os, "geteuid", lambda: actual_uid + 1)
    with pytest.raises(PostgresCredentialError, match="有效 UID"):
        postgres_credentials._read_stable_secret(path)


@pytestmark_posix
def test_stable_secret_rejects_mode_and_symlink(
    tmp_path: Path,
) -> None:
    """可写文件或符号链接即使内容相同也不能作为凭据来源。"""

    path = tmp_path / "postgres.json"
    link = tmp_path / "postgres-link.json"
    path.write_text(_credential_document(), encoding="utf-8")
    path.chmod(0o600)
    with pytest.raises(PostgresCredentialError, match="0400"):
        postgres_credentials._read_stable_secret(path)
    path.chmod(0o400)
    link.symlink_to(path)
    with pytest.raises(PostgresCredentialError, match="不可安全打开"):
        postgres_credentials._read_stable_secret(link)


@pytestmark_posix
def test_stable_secret_rejects_atomic_path_replacement_during_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """即使已打开句柄内容稳定，目录项在读取期间被替换也必须失败。"""

    path = tmp_path / "postgres.json"
    replacement = tmp_path / "replacement.json"
    path.write_text(_credential_document(), encoding="utf-8")
    path.chmod(0o400)
    replacement.write_text(_credential_document(host="attacker.invalid"), encoding="utf-8")
    replacement.chmod(0o400)
    original_read = os.read
    replaced = False

    def _replace_after_first_read(descriptor: int, size: int) -> bytes:
        nonlocal replaced
        value = original_read(descriptor, size)
        if value and not replaced:
            replaced = True
            os.replace(replacement, path)
        return value

    monkeypatch.setattr(os, "read", _replace_after_first_read)
    with pytest.raises(PostgresCredentialError, match="读取期间变化|被替换"):
        postgres_credentials._read_stable_secret(path)
