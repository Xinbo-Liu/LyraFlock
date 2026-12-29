"""从固定文件 Secret 建立受控 PostgreSQL 连接，普通消费者始终使用显式事务。

本模块封装知识库子系统的 ``psycopg`` 连接。调用方只能选择冻结的凭据
消费者 profile，并沿用任务已认证的正式或隔离联调服务端点 profile；未传端点时使用正式部署。
固定服务名、Secret 路径、角色、端口、数据库及传输模式均不接受任意配置或环境覆盖。
网络连接使用闭集部署 profile 的数值 hostaddr；固定 host 仍随连接参数和服务端身份核对，
不依赖宿主或容器的名称解析结果。
只有固定物理删除维护入口可在同样的认证后取得自动提交连接，以执行事务块外维护语句。
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from typing import Final, NoReturn, Protocol

import psycopg

from knowledge_base.adapters.postgres.contract import (
    POSTGRES_CONNECTION_POLICY_V1,
    PostgresConnectionError,
    PostgresCredentialError,
    PostgresCredentialProfileV1,
    PostgresStatementExecutionError,
    PostgresStatementRejectedError,
)
from knowledge_base.adapters.postgres.credentials import (
    PostgresHostControlBindingV1,
    _CredentialBindingV1,
    _credentials_for_profile,
    _PostgresConnectionFileV1,
)
from knowledge_base.adapters.postgres.protocol import (
    AsyncPostgresCursorPort,
    AsyncPostgresTransactionConnectionPort,
    PostgresTransactionConnectionPort,
)
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)

__all__ = [
    "open_postgres_async_transaction_connection",
    "postgres_async_transaction_cursor_v1",
    "open_postgres_maintenance_connection_v1",
    "open_postgres_transaction_connection",
    "postgres_async_connection_idle_v1",
    "postgres_file_work_notifications_v1",
]

_EXPOSED_STATEMENT_FAILURE_CODES: Final[frozenset[str]] = frozenset({
    "analysis_header_forbidden", "analysis_space_unavailable", "analysis_version_retired",
    "analysis_catalog_identity_invalid", "analysis_degraded_manifest_invalid", "analysis_manifest_digest_invalid",
    "analysis_source_universe_invalid", "analysis_freshness_digest_invalid", "analysis_selected_source_missing",
    "analysis_material_page_forbidden", "analysis_material_source_unbound",
    "analysis_guard_forbidden", "analysis_guard_identity_invalid",
    "analysis_guard_frozen_version_changed",
    "request_digest_conflict", "space_access_revision_conflict", "space_state_disallows_command",
    "management_access_denied",
    "publication_action_unavailable", "publication_draft_invalid", "publication_draft_capacity_exceeded",
    "publication_policy_invalid",
    "publication_rule_no_longer_applies", "publication_preflight_blocked",
    "publication_revision_changed", "publication_snapshot_changed",
    "publication_step_still_running", "publication_lease_lost", "publication_result_mismatch",
    "publication_retry_unavailable", "publication_step_invalid", "publication_stopped",
    "operation_request_conflict",
    "source_access_revision_conflict", "source_recycle_state_conflict", "source_restore_not_allowed",
    "source_restore_acl_unavailable", "source_permanent_deletion_started",
    "source_restore_state_changed", "source_restore_window_expired", "source_restore_version_unavailable",
    "source_restore_package_unavailable", "source_restore_rights_not_effective", "source_restore_rights_expired",
    "source_restore_rights_unavailable",
    "usage_rule_revision_conflict", "usage_rule_confirmation_required",
    "source_rights_confirmation_conflict", "source_rights_window_unavailable",
    "knowledge_version_state_conflict", "knowledge_version_activation_precondition_failed",
    "knowledge_version_not_active_for_space", "build_access_revision_mismatch",
    "build_selected_source_changed",
    "build_source_set_incomplete", "build_document_scope_invalid",
    "knowledge_document_build_not_publishable",
    "development_evaluation_target_unavailable", "development_evaluation_definition_unavailable",
    "development_evaluation_document_scope_invalid", "development_evaluation_request_invalid",
    "evaluation_definition_identity_conflict", "evaluation_definition_revision_conflict",
    "evaluation_definition_space_unavailable", "evaluation_definition_sources_unavailable",
    "evaluation_definition_incomplete", "evaluation_definition_already_published",
    "evaluation_object_unavailable", "evaluation_object_access_unavailable",
    "evaluation_run_unavailable", "evaluation_run_identity_conflict", "evaluation_run_already_finished",
    "evaluation_axis_unavailable", "evaluation_axis_identity_conflict", "evaluation_observations_incomplete",
    "evaluation_review_target_unavailable", "evaluation_review_revision_conflict", "evaluation_review_request_conflict",
    "evaluation_definition_head_changed", "evaluation_preparation_input_invalid",
    "evaluation_preparation_sources_unavailable", "evaluation_preparation_unavailable",
    "evaluation_preparation_not_running", "evaluation_preparation_result_invalid",
    "evaluation_preparation_input_changed", "evaluation_preparation_incomplete",
    "evaluation_preparation_failure_invalid",
})
_EXTRA_LIBPQ_ENVIRONMENT_VARIABLES: Final[frozenset[str]] = frozenset(
    {
        "PGDATESTYLE",
        "PGSERVICEFILE",
        "PGSYSCONFDIR",
        "PGTZ",
    }
)
_LIBPQ_ENVIRONMENT_VARIABLES: Final[frozenset[str]] = (
    frozenset(
        option.envvar.decode("ascii") for option in psycopg.pq.Conninfo.get_defaults() if option.envvar is not None
    )
    | _EXTRA_LIBPQ_ENVIRONMENT_VARIABLES
)


class _PostgresConnectionInfoPort(Protocol):
    """连接建立后从 libpq 与服务端完整状态提取身份证明所需的只读字段。"""

    @property
    def user(self) -> str:
        """返回实际认证角色。"""

        ...

    @property
    def dbname(self) -> str:
        """返回实际数据库。"""

        ...

    @property
    def host(self) -> str:
        """返回连接参数中的固定主机名。"""

        ...

    @property
    def hostaddr(self) -> str:
        """返回 libpq 实际使用的解析地址。"""

        ...

    @property
    def port(self) -> int:
        """返回实际端口。"""

        ...

    @property
    def options(self) -> str:
        """返回启动阶段实际使用的服务端选项。"""

        ...

    @property
    def server_version(self) -> int:
        """返回服务端数值版本。"""

        ...

    def get_parameters(self) -> dict[str, str]:
        """返回 libpq 实际使用的非默认连接参数。"""

        ...

    def parameter_status(self, parameter_name: str) -> str | None:
        """返回 PostgreSQL 启动时报告的参数状态。"""

        ...


@contextmanager
def open_postgres_transaction_connection(
    profile: PostgresCredentialProfileV1,
    *,
    endpoints: KnowledgeServiceEndpointsV1 | None = None,
) -> Iterator[PostgresTransactionConnectionPort]:
    """为固定 profile 建立关闭 autocommit 的同步事务连接。

    未传端点时使用正式部署。显式端点的任务证明由调用方所在的组合与协议边界验证；
    本模块核对端点闭集类型、数值路由与实际连接身份，不重新认证父任务。

    参数:
        profile（PostgresCredentialProfileV1）表示固定角色及 Secret 路径的消费者身份。
        endpoints（KnowledgeServiceEndpointsV1 | None）表示任务已认证的服务端点；为空时只允许正式端点。

    产出:
        PostgresTransactionConnectionPort: 逐次产出一个已核对服务端身份且关闭自动提交的连接。
    """

    with _open_postgres_sync_connection(profile, endpoints=endpoints) as connection:
        yield connection


@contextmanager
def open_postgres_maintenance_connection_v1(
    *,
    endpoints: KnowledgeServiceEndpointsV1 | None = None,
) -> Iterator[PostgresTransactionConnectionPort]:
    """只为固定 PostgreSQL 删除维护取得自动提交控制连接。

    VACUUM 和 CHECKPOINT 不能置于业务事务；消费者仍只执行登记表的维护语句，
    不接受调用方选择角色、凭据、SQL 或自动提交模式。

    参数:
        endpoints（KnowledgeServiceEndpointsV1 | None）表示当前已认证任务的固定服务端点。

    产出:
        PostgresTransactionConnectionPort: 身份核验后开启自动提交的唯一控制连接。
    """

    with _open_postgres_sync_connection(PostgresCredentialProfileV1.CONTROL_SERVICE, endpoints=endpoints) as connection:
        connection.autocommit = True
        yield connection


@contextmanager
def _open_postgres_sync_connection(
    profile: PostgresCredentialProfileV1,
    *,
    endpoints: KnowledgeServiceEndpointsV1 | None,
) -> Iterator[psycopg.Connection[tuple[object, ...]]]:
    """共享同步连接认证和关闭边界；只向本模块返回具体供应商连接。"""

    binding, credentials = _credentials_for_profile(profile)
    selected_endpoints = _selected_service_endpoints(endpoints)
    connection: psycopg.Connection[tuple[object, ...]] | None = None
    try:
        _reject_libpq_environment_overrides()
        hostaddr = selected_endpoints.postgres_hostaddr
        connection = psycopg.connect(
            _fixed_conninfo(credentials, hostaddr=hostaddr),
            autocommit=False,
            prepare_threshold=5,
        )
        _validate_server_identity(
            connection_info=connection.info,
            expected_hostaddr=hostaddr,
            binding=binding,
            autocommit=connection.autocommit,
        )
        yield connection
    except (PostgresCredentialError, PostgresConnectionError):
        raise
    except psycopg.Error as error:
        _raise_sanitized_postgres_error(error)
    finally:
        if connection is not None:
            with suppress(psycopg.Error):
                connection.close()


@asynccontextmanager
async def open_postgres_async_transaction_connection(
    profile: PostgresCredentialProfileV1,
    *,
    endpoints: KnowledgeServiceEndpointsV1 | None = None,
    host_control: PostgresHostControlBindingV1 | None = None,
) -> AsyncIterator[AsyncPostgresTransactionConnectionPort]:
    """为固定 profile 建立关闭 autocommit 的异步事务连接。

    参数:
        profile（PostgresCredentialProfileV1）表示固定角色及 Secret 路径的消费者身份。
        endpoints（KnowledgeServiceEndpointsV1 | None）表示任务已认证的服务端点；为空时只允许正式端点。
        host_control（PostgresHostControlBindingV1 | None）表示固定宿主持有的安装能力；普通容器不传此项。

    产出:
        AsyncPostgresTransactionConnectionPort: 逐次产出一个已核对身份的异步事务连接。
    """

    connection: psycopg.AsyncConnection[tuple[object, ...]] | None = None
    try:
        _reject_libpq_environment_overrides()
        if host_control is None:
            binding, credentials = _credentials_for_profile(profile)
            hostaddr = _selected_service_endpoints(endpoints).postgres_hostaddr
        else:
            binding, credentials, hostaddr = await asyncio.to_thread(
                host_control.connection_identity, profile, endpoints,
            )
        connection = await psycopg.AsyncConnection.connect(
            _fixed_conninfo(credentials, hostaddr=hostaddr),
            autocommit=False,
            prepare_threshold=5,
        )
        _validate_server_identity(
            connection_info=connection.info,
            expected_hostaddr=hostaddr,
            binding=binding,
            autocommit=connection.autocommit,
        )
        yield connection
    except (PostgresCredentialError, PostgresConnectionError):
        raise
    except psycopg.Error as error:
        _raise_sanitized_postgres_error(error)
    finally:
        if connection is not None:
            with suppress(psycopg.Error):
                await connection.close()


@asynccontextmanager
async def postgres_async_transaction_cursor_v1(
    connection: AsyncPostgresTransactionConnectionPort,
) -> AsyncIterator[AsyncPostgresCursorPort]:
    """在既有受控连接上开启一次短事务，并统一脱敏后续驱动错误。

    参数:
        connection（AsyncPostgresTransactionConnectionPort）表示由本模块建立且仍处于调用方独占期的连接。

    产出:
        AsyncPostgresCursorPort: 与本次事务绑定的最小异步游标。
    """

    try:
        async with connection.transaction(), connection.cursor() as cursor:
            yield cursor
    except psycopg.Error as error:
        _raise_sanitized_postgres_error(error)


async def postgres_file_work_notifications_v1(
    *, endpoints: KnowledgeServiceEndpointsV1 | None, host_control: PostgresHostControlBindingV1 | None,
) -> AsyncIterator[None]:
    """以原控制身份订阅固定空载荷；LISTEN 提交后在事务外等待，关闭时释放专用连接。"""
    async with open_postgres_async_transaction_connection(
        PostgresCredentialProfileV1.CONTROL_SERVICE, endpoints=endpoints, host_control=host_control,
    ) as connection:
        if not isinstance(connection, psycopg.AsyncConnection):
            raise PostgresConnectionError("PostgreSQL 通知连接身份无效")
        async with connection.transaction(), connection.cursor() as cursor:
            await cursor.execute("LISTEN kb_file_work")
        async for notification in connection.notifies():
            if notification.channel == "kb_file_work" and not notification.payload:
                yield None


def postgres_async_connection_idle_v1(connection: AsyncPostgresTransactionConnectionPort) -> bool:
    """确认固定驱动连接已结束事务，防止请求内复用遗留事务或错误状态。

    参数:
        connection（AsyncPostgresTransactionConnectionPort）表示唯一连接边界建立的异步连接。
    返回:
        bool: 仅真实驱动报告 IDLE 时允许再次借用，未知实现不猜测空闲。
    """
    return isinstance(connection, psycopg.AsyncConnection) and (
        connection.info.transaction_status is psycopg.pq.TransactionStatus.IDLE
    )


def _reject_libpq_environment_overrides() -> None:
    """拒绝 libpq 会采纳的非空环境入口，避免进程现场扩展连接身份。"""

    if any(os.environ.get(name) for name in _LIBPQ_ENVIRONMENT_VARIABLES):
        raise PostgresConnectionError("PostgreSQL libpq 环境连接入口未清空")


def _selected_service_endpoints(
    endpoints: KnowledgeServiceEndpointsV1 | None,
) -> KnowledgeServiceEndpointsV1:
    """只接受闭集端点值；所有未传端点的调用均明确选择正式部署。"""

    if endpoints is None:
        return KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION)
    if not isinstance(endpoints, KnowledgeServiceEndpointsV1):
        raise PostgresConnectionError("PostgreSQL 服务端点不在冻结集合")
    return endpoints


def _fixed_conninfo(
    credentials: _PostgresConnectionFileV1,
    *,
    hostaddr: str,
) -> str:
    """构造同步与异步共用的完整 conninfo，显式固定路由、会话与认证。"""

    return psycopg.conninfo.make_conninfo(
        user=credentials.user,
        password=credentials.password,
        host=credentials.host,
        hostaddr=hostaddr,
        dbname=POSTGRES_CONNECTION_POLICY_V1.database_name,
        port=POSTGRES_CONNECTION_POLICY_V1.database_port,
        connect_timeout=credentials.connect_timeout,
        options=POSTGRES_CONNECTION_POLICY_V1.session_options,
        application_name=POSTGRES_CONNECTION_POLICY_V1.application_name,
        client_encoding="UTF8",
        target_session_attrs="read-write",
        load_balance_hosts="disable",
        require_auth="scram-sha-256",
        channel_binding="disable",
        sslmode=POSTGRES_CONNECTION_POLICY_V1.transport_sslmode,
        sslnegotiation="postgres",
        sslcompression="0",
        sslcertmode="disable",
        sslsni="0",
        gssencmode="disable",
        gssdelegation="0",
        min_protocol_version="3.0",
        max_protocol_version="3.0",
    )


def _validate_server_identity(
    *,
    connection_info: _PostgresConnectionInfoPort,
    expected_hostaddr: str,
    binding: _CredentialBindingV1,
    autocommit: bool,
) -> None:
    """重新读取并核对 libpq conninfo、服务端参数、版本和事务身份后才交付连接。"""

    if autocommit:
        raise PostgresConnectionError("PostgreSQL 事务连接意外启用了 autocommit")
    if (
        connection_info.user != binding.expected_user
        or connection_info.dbname != POSTGRES_CONNECTION_POLICY_V1.database_name
        or connection_info.host != POSTGRES_CONNECTION_POLICY_V1.database_host
        or connection_info.hostaddr != expected_hostaddr
        or connection_info.port != POSTGRES_CONNECTION_POLICY_V1.database_port
        or connection_info.options != POSTGRES_CONNECTION_POLICY_V1.session_options
        or not POSTGRES_CONNECTION_POLICY_V1.supports_server_version(connection_info.server_version)
    ):
        raise PostgresConnectionError("PostgreSQL 服务端连接身份与冻结配置不一致")

    parameters = connection_info.get_parameters()
    expected_parameters = {
        "application_name": POSTGRES_CONNECTION_POLICY_V1.application_name,
        "channel_binding": "disable",
        "client_encoding": "UTF8",
        "connect_timeout": str(POSTGRES_CONNECTION_POLICY_V1.connect_timeout_seconds),
        "dbname": POSTGRES_CONNECTION_POLICY_V1.database_name,
        "host": POSTGRES_CONNECTION_POLICY_V1.database_host,
        "hostaddr": expected_hostaddr,
        "max_protocol_version": "3.0",
        "min_protocol_version": "3.0",
        "options": POSTGRES_CONNECTION_POLICY_V1.session_options,
        "require_auth": "scram-sha-256",
        "sslcertmode": "disable",
        "sslmode": POSTGRES_CONNECTION_POLICY_V1.transport_sslmode,
        "sslsni": "0",
        "target_session_attrs": "read-write",
        "user": binding.expected_user,
    }
    if any(parameters.get(key) != value for key, value in expected_parameters.items()):
        raise PostgresConnectionError("PostgreSQL libpq 生效参数与冻结配置不一致")
    safe_default_parameters = {
        "gssdelegation": "0",
        "gssencmode": "disable",
        "load_balance_hosts": "disable",
        "sslcompression": "0",
        "sslnegotiation": "postgres",
    }
    if any(
        parameters.get(key) not in (None, value) for key, value in safe_default_parameters.items()
    ) or parameters.get("service") not in (None, ""):
        raise PostgresConnectionError("PostgreSQL libpq 可选参数与冻结配置不一致")

    expected_status = {
        "client_encoding": "UTF8",
        "DateStyle": "ISO, YMD",
        "integer_datetimes": "on",
        "is_superuser": "off",
        "server_encoding": "UTF8",
        "session_authorization": binding.expected_user,
        "standard_conforming_strings": "on",
        "TimeZone": "UTC",
    }
    if any(connection_info.parameter_status(key) != value for key, value in expected_status.items()):
        raise PostgresConnectionError("PostgreSQL 启动参数与登记配置不一致")


def _raise_sanitized_postgres_error(error: psycopg.Error) -> NoReturn:
    """区分连接故障、已知业务拒绝和语句故障，供应商正文均不越过适配器。"""

    if (error.sqlstate == "23505" and error.diag.schema_name == "kb_control"
            and error.diag.table_name == "space_registry" and error.diag.constraint_name in {
                "space_active_private_mapping_unique", "space_active_public_mapping_unique",
            }):
        # 并发创建也由数据库唯一约束裁决；只映射已知空间冲突，其他约束错误仍是语句故障。
        raise PostgresStatementRejectedError("space_mapping_conflict") from None
    primary = error.diag.message_primary
    raw_text = str(error)
    for failure_code in _EXPOSED_STATEMENT_FAILURE_CODES:
        if primary == failure_code or raw_text == failure_code:
            raise PostgresStatementRejectedError(failure_code) from None
    # SQLSTATE 的连接、认证、服务关闭类别与没有服务端响应的驱动故障属于连接问题。
    # 类型歧义、约束、死锁等语句/事务错误不能误报为网络故障。
    state = error.sqlstate
    if (state is not None and (state[:2] in {"08", "28"} or state in {"57P01", "57P02", "57P03"})) or (
        state is None and isinstance(error, psycopg.OperationalError | psycopg.InterfaceError)
    ):
        raise PostgresConnectionError(
            "PostgreSQL 受控连接不可用",
            retryable=state is None or state[:2] != "28" and state != "08P01",
        ) from None
    raise PostgresStatementExecutionError(state) from None
