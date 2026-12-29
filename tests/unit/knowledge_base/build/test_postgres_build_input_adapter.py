"""验证索引构建输入只经固定 PostgreSQL 分页函数读取。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Self, cast

import pytest

import knowledge_base.adapters.postgres.build_input as adapter_module
from knowledge_base.adapters.postgres.build_input import (
    PostgresBuildInputError,
    PostgresBuildInputReader,
)
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.domain.build.build_input import BuildInputPageV1
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)

_UUID7_TIMESTAMP = 0x018F0A123456
_ACCEPTED_AT = datetime(2026, 8, 31, 8, 0, tzinfo=UTC)


def _uuid7(sequence: int) -> str:
    """生成规范且可按 UUID 字节比较的确定 UUIDv7。"""

    value = (_UUID7_TIMESTAMP << 80) | (0x7 << 76) | ((sequence & 0xFFF) << 64) | (0b10 << 62) | sequence
    return str(uuid.UUID(int=value))


_OPERATION_REF = _uuid7(1)
_ATTEMPT_REF = _uuid7(2)
_WORKER_START_REF = _uuid7(3)
_KNOWLEDGE_VERSION_REF = _uuid7(4)
_ENDPOINTS = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION)


class _AsyncUnitOfWork:
    """提供事务和游标需要的异步上下文。"""

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None:
        return None


class _Cursor(_AsyncUnitOfWork):
    """顺序返回多行并记录只读快照与固定分页语句。"""

    def __init__(
        self,
        rows: Sequence[Sequence[object]],
        *,
        execute_error: Exception | None = None,
    ) -> None:
        self._rows = iter(rows)
        self._execute_error = execute_error
        self.calls: list[tuple[str, Sequence[object] | None]] = []

    async def execute(self, query: str, params: Sequence[object] | None = None) -> object:
        self.calls.append((query, params))
        if self._execute_error is not None:
            raise self._execute_error
        return object()

    async def fetchone(self) -> Sequence[object] | None:
        return next(self._rows, None)


class _Connection:
    """提供适配器需要的最小异步事务连接。"""

    autocommit = False

    def __init__(self, cursor: _Cursor) -> None:
        self._cursor = cursor

    def transaction(self) -> AbstractAsyncContextManager[object]:
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        return cast(AbstractAsyncContextManager[object], _AsyncUnitOfWork())

    def cursor(self) -> _Cursor:
        return self._cursor


def _row(
    sequence: int,
    *,
    binding_overrides: Mapping[int, object] | None = None,
    material_overrides: Mapping[int, object] | None = None,
) -> tuple[object, ...]:
    """形成固定函数返回的一项 27 列材料。"""

    row: list[object] = [
        "sha256:" + "11" * 32,
        b"\x22" * 32,
        9,
        _ACCEPTED_AT,
        uuid.UUID(_KNOWLEDGE_VERSION_REF),
        uuid.UUID(_uuid7(100 + sequence)),
        uuid.UUID(_uuid7(1_000 + sequence)),
        uuid.UUID(_uuid7(2_000 + sequence)),
        b"\x33" * 32,
        _ACCEPTED_AT - timedelta(days=1),
        _ACCEPTED_AT + timedelta(days=1),
        _ACCEPTED_AT - timedelta(hours=1),
        "Asia/Shanghai",
        f"资料 {sequence}",
        f"版本 {sequence}",
        "organization_private",
        uuid.UUID(_uuid7(3_000 + sequence)),
        "sha256:" + "44" * 32,
        b"\x55" * 32,
        128,
        "prose",
        f"page:{sequence}",
        b"\x66" * 32,
        b"\x77" * 32,
        {"language": "zh-CN", "sequence": sequence},
        uuid.UUID(_uuid7(3_500 + sequence)),
        3,
    ]
    for overrides in (binding_overrides, material_overrides):
        if overrides is not None:
            for index, value in overrides.items():
                row[index] = value
    return tuple(row)


def _install_connection(
    monkeypatch: pytest.MonkeyPatch,
    rows: Sequence[Sequence[object]],
    *,
    execute_error: Exception | None = None,
) -> tuple[_Cursor, list[tuple[PostgresCredentialProfileV1, KnowledgeServiceEndpointsV1]]]:
    """安装仅记录凭据 profile 的异步连接替身。"""

    cursor = _Cursor(rows, execute_error=execute_error)
    profiles: list[tuple[PostgresCredentialProfileV1, KnowledgeServiceEndpointsV1]] = []

    @asynccontextmanager
    async def open_connection(
        profile: PostgresCredentialProfileV1,
        *,
        endpoints: KnowledgeServiceEndpointsV1,
    ) -> AsyncIterator[_Connection]:
        profiles.append((profile, endpoints))
        yield _Connection(cursor)

    monkeypatch.setattr(adapter_module, "open_postgres_async_transaction_connection", open_connection)
    return cursor, profiles


def _read(
    *,
    after_material_ref: str | None = None,
) -> BuildInputPageV1 | None:
    """以固定三项任务身份执行一次分页读取。"""

    return asyncio.run(
        PostgresBuildInputReader(endpoints=_ENDPOINTS).read_page(
            operation_ref=_OPERATION_REF,
            attempt_ref=_ATTEMPT_REF,
            worker_start_ref=_WORKER_START_REF,
            after_material_ref=after_material_ref,
        )
    )


def test_reader_uses_import_build_profile_and_fixed_result_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """读取只使用资料处理凭据、27 列和四参数固定函数。"""

    cursor, profiles = _install_connection(monkeypatch, [_row(1), _row(2)])

    page = _read(after_material_ref=_uuid7(99))

    assert page is not None
    assert page.binding.source_snapshot_ref == "sha256:" + "11" * 32
    assert page.binding.build_input_digest == b"\x22" * 32
    assert page.binding.built_access_revision == 9
    assert page.binding.operation_accepted_at == _ACCEPTED_AT
    assert page.binding.knowledge_version_ref == _KNOWLEDGE_VERSION_REF
    assert [item.material_ref for item in page.materials] == [_uuid7(101), _uuid7(102)]
    assert page.materials[0].material_metadata == {"language": "zh-CN", "sequence": 1}
    assert page.next_after_material_ref is None
    assert profiles == [(PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE, _ENDPOINTS)]
    assert cursor.calls[0] == (
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY",
        None,
    )
    assert len(cursor.calls) == 2
    query, parameters = cursor.calls[1]
    assert query.count("kb_control.claim_build_attempt") == 1
    assert "'read_build_input_page'" in query
    assert query.count("%s::uuid") == 4
    assert "SELECT source_snapshot_ref, build_input_digest, built_access_revision" in query
    assert "acl_policy_ref, acl_policy_version" in query
    assert parameters == (_OPERATION_REF, _ATTEMPT_REF, _WORKER_START_REF, _uuid7(99))


def test_exactly_full_page_returns_last_material_as_next_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    """恰好 256 项时由最后材料引用继续读取下一页。"""

    _install_connection(monkeypatch, [_row(sequence) for sequence in range(1, 257)])

    page = _read()

    assert page is not None
    assert len(page.materials) == 256
    assert page.next_after_material_ref == _uuid7(356)


def test_empty_result_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """数据库没有固定材料时不伪造空页。"""

    _install_connection(monkeypatch, [])
    assert _read() is None


@pytest.mark.parametrize("column_count", [26, 28])
def test_column_count_mismatch_is_sanitized(
    monkeypatch: pytest.MonkeyPatch,
    column_count: int,
) -> None:
    """返回列缺失或增加都按同一脱敏错误失败。"""

    row = _row(1)
    changed_row = row[:26] if column_count == 26 else (*row, "unexpected")
    _install_connection(monkeypatch, [changed_row])

    with pytest.raises(PostgresBuildInputError, match="^build_input_read_failed$"):
        _read()


@pytest.mark.parametrize(
    ("index", "invalid_value"),
    [
        (1, b"short"),
        (2, 0),
        (8, b"short"),
        (12, ""),
        (17, "not-a-content-ref"),
        (19, 0),
        (20, "image"),
        (24, []),
        (26, 0),
    ],
)
def test_field_contract_mismatch_is_sanitized(
    monkeypatch: pytest.MonkeyPatch,
    index: int,
    invalid_value: object,
) -> None:
    """摘要、文本、大小、材料类型、元数据和策略版本变化均失败。"""

    _install_connection(monkeypatch, [_row(1, material_overrides={index: invalid_value})])

    with pytest.raises(PostgresBuildInputError, match="^build_input_read_failed$"):
        _read()


def test_binding_mismatch_within_page_is_sanitized(monkeypatch: pytest.MonkeyPatch) -> None:
    """同页任一固定构建身份变化都被拒绝。"""

    _install_connection(
        monkeypatch,
        [_row(1), _row(2, binding_overrides={0: "sha256:" + "aa" * 32})],
    )

    with pytest.raises(PostgresBuildInputError, match="^build_input_read_failed$"):
        _read()


@pytest.mark.parametrize(
    "rows",
    [
        [_row(2), _row(1)],
        [_row(1), _row(1)],
    ],
)
def test_material_order_or_duplicate_is_sanitized(
    monkeypatch: pytest.MonkeyPatch,
    rows: Sequence[Sequence[object]],
) -> None:
    """材料 UUID 字节逆序或重复都被拒绝。"""

    _install_connection(monkeypatch, rows)

    with pytest.raises(PostgresBuildInputError, match="^build_input_read_failed$"):
        _read()


@pytest.mark.parametrize(
    "overrides",
    [
        {9: _ACCEPTED_AT + timedelta(seconds=1)},
        {10: _ACCEPTED_AT},
    ],
)
def test_material_times_must_cover_operation_acceptance(
    monkeypatch: pytest.MonkeyPatch,
    overrides: Mapping[int, object],
) -> None:
    """权利授权必须覆盖接受时点；业务日期不承担许可判断。"""

    _install_connection(monkeypatch, [_row(1, material_overrides=overrides)])

    with pytest.raises(PostgresBuildInputError, match="^build_input_read_failed$"):
        _read()


@pytest.mark.parametrize("offset", (-365, 0, 365))
def test_business_date_is_preserved_outside_the_rights_window(
    monkeypatch: pytest.MonkeyPatch, offset: int,
) -> None:
    """历史、当日和未来业务日期均是输入事实，不能由接受时点裁成禁读。"""
    business_at = _ACCEPTED_AT + timedelta(days=offset)
    _install_connection(monkeypatch, [_row(1, material_overrides={11: business_at})])
    page = _read()
    assert page is not None and page.materials[0].business_effective_at == business_at


def test_more_than_fixed_page_size_is_sanitized(monkeypatch: pytest.MonkeyPatch) -> None:
    """函数若错误返回第 257 项，适配器不静默截断。"""

    _install_connection(monkeypatch, [_row(sequence) for sequence in range(1, 258)])

    with pytest.raises(PostgresBuildInputError, match="^build_input_read_failed$"):
        _read()


@pytest.mark.parametrize(
    ("field_name", "invalid_value"),
    [
        ("operation_ref", "123e4567-e89b-42d3-a456-426614174000"),
        ("attempt_ref", "INVALID"),
        ("worker_start_ref", _uuid7(3).upper()),
        ("after_material_ref", "123e4567-e89b-42d3-a456-426614174000"),
    ],
)
def test_request_uuid_must_be_canonical_v7(field_name: str, invalid_value: str) -> None:
    """四项调用身份均在连接前按规范 UUIDv7 核对。"""

    arguments = {
        "operation_ref": _OPERATION_REF,
        "attempt_ref": _ATTEMPT_REF,
        "worker_start_ref": _WORKER_START_REF,
        "after_material_ref": None,
    }
    arguments[field_name] = invalid_value

    with pytest.raises(PostgresBuildInputError, match="^build_input_request_invalid$"):
        asyncio.run(
            # 负向类型测试：参数字典故意含有不符合读取器签名的值。
            PostgresBuildInputReader(endpoints=_ENDPOINTS).read_page(**arguments)  # type: ignore[arg-type]
        )


def test_database_error_is_sanitized(monkeypatch: pytest.MonkeyPatch) -> None:
    """数据库异常不得把地址、凭据或原异常文本带到调用边界。"""

    _install_connection(
        monkeypatch,
        [],
        execute_error=RuntimeError("postgresql://secret-user:secret-password@private-host"),
    )

    with pytest.raises(PostgresBuildInputError, match="^build_input_read_failed$") as captured:
        _read()
    assert captured.value.__cause__ is None
    assert "secret" not in str(captured.value)
