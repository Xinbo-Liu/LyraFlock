"""验证 PostgreSQL 唯一建库基线的身份、分片装配、安装判定与目录失败关闭。"""

from __future__ import annotations

import hashlib
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import knowledge_base.adapters.postgres.baseline_resources as baseline_resources
import knowledge_base.adapters.postgres.descriptions as descriptions
import knowledge_base.adapters.postgres.migrations as migrations
from agent_contracts.release_identity import KNOWLEDGE_BASE_CONTRACT_VERSION
from knowledge_base.adapters.postgres.catalog_identity import (
    EXPECTED_RELATION_DIGESTS,
    POSTGRES_BASELINE_ARTIFACT_VERSION,
)
from scripts.docs.knowledge_base.candidate.entrypoint_layout import require_candidate_naming_profile

_DIGEST_B = "b" * 64


def test_sql_baseline_preserves_portable_function_body_bytes() -> None:
    """函数正文参与 PostgreSQL 身份；两平台发布必须共同消费 LF 原字节。"""
    resources = migrations.migration_files()
    assert resources and all(b"\r" not in resource.read_bytes() for resource in resources)


class _MigrationCursor:
    """记录安装器选择的 SQL；目录读取由测试注入的快照承担。"""

    def __init__(self, connection: _MigrationConnection) -> None:
        self._connection = connection

    def __enter__(self) -> _MigrationCursor:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, query: str, params: object = None) -> None:
        self._connection.executions.append((query, params))

    def fetchone(self) -> tuple[object, ...] | None:
        return None

    def fetchall(self) -> tuple[tuple[object, ...], ...]:
        return ()


class _MigrationConnection:
    """提供安装器所需的最小关闭 autocommit 连接。"""

    autocommit = False

    def __init__(self) -> None:
        self.executions: list[tuple[str, object]] = []

    def cursor(self) -> _MigrationCursor:
        return _MigrationCursor(self)

    def transaction(self) -> Any:
        return nullcontext()


class _CatalogIdentityCursor:
    """返回目录头并记录数据库身份查询次数。"""

    def __init__(self) -> None:
        self.executions: list[str] = []

    def __enter__(self) -> _CatalogIdentityCursor:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, query: str, params: object = None) -> None:
        del params
        self.executions.append(query)

    def fetchone(self) -> tuple[object, ...]:
        return (
            "knowledge_base",
            "kb_migrator",
            "kb_control_owner",
            "180006",
            "on",
            "UTF8",
            "C.UTF-8",
            "C.UTF-8",
            "UTC",
            "on",
            "off",
        )

    def fetchall(self) -> tuple[tuple[object, ...], ...]:
        return ()


class _CatalogIdentityConnection:
    """复用同一游标暴露目录查询往返计数。"""

    autocommit = False

    def __init__(self) -> None:
        self.cursor_instance = _CatalogIdentityCursor()

    def cursor(self) -> _CatalogIdentityCursor:
        return self.cursor_instance

    def transaction(self) -> Any:
        return nullcontext()


def _catalog_snapshot() -> migrations.CatalogSnapshot:
    """使用当前源定义的不可变预期快照，反例只修改实际观察。"""
    return migrations.locked_catalog_snapshot()


def _empty_catalog_snapshot(complete: migrations.CatalogSnapshot) -> migrations.CatalogSnapshot:
    """保留 init-once 身份，但不包含任何项目 schema 或业务对象。"""

    bootstrap_grants = tuple(row for row in complete.grants if "|DATABASE|" in row or "|FUNCTION|pg_catalog." in row)
    return replace(
        complete,
        schemas=("public|pg_database_owner",),
        tables=(),
        functions=(),
        views=(),
        grants=bootstrap_grants,
        default_privileges=migrations._BOOTSTRAP_DEFAULT_PRIVILEGES,
        rls=(),
    )


def _prepare_runner(
    monkeypatch: pytest.MonkeyPatch,
    *,
    expected: migrations.CatalogSnapshot,
    snapshots: list[migrations.CatalogSnapshot],
) -> None:
    """让测试聚焦目录状态机，不绕过实际 DDL 内容读取。"""

    monkeypatch.setattr(migrations, "_assert_expected_postgresql_version", lambda _cursor: None)
    monkeypatch.setattr(migrations, "_locked_catalog_snapshot", lambda _sql: expected)
    monkeypatch.setattr(migrations, "read_catalog_snapshot", lambda _connection: snapshots.pop(0))


def test_default_privilege_query_binds_manifest_owner_and_schema_identities() -> None:
    """default ACL 预期槽位必须参数绑定 manifest 身份，不在 pg_catalog 查询里复制角色或 Schema。"""

    connection = _MigrationConnection()
    with connection.cursor() as cursor:
        assert migrations._read_default_privilege_rows(cursor) == ()

    query, params = connection.executions[-1]
    assert "'kb_catalog_owner'" not in query
    assert "'kb_control_owner'" not in query
    assert "'kb_catalog'" not in query
    assert "'kb_control'" not in query
    assert params == (
        migrations._CATALOG_OWNER_ROLE,
        migrations._CATALOG_OWNER_ROLE,
        migrations._CATALOG_SCHEMA,
        migrations._CATALOG_OWNER_ROLE,
        migrations._CATALOG_SCHEMA,
        migrations._CONTROL_OWNER_ROLE,
        migrations._CONTROL_OWNER_ROLE,
        migrations._CONTROL_SCHEMA,
        migrations._CONTROL_OWNER_ROLE,
        migrations._CONTROL_SCHEMA,
        migrations._SYNTHETIC_DEFAULT_ACL_GRANTOR,
    )


def test_catalog_snapshot_reads_database_identity_and_environment_in_one_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一 pg_database 行及 server settings 不应拆成两个数据库往返。"""

    connection = _CatalogIdentityConnection()
    monkeypatch.setattr(migrations, "_read_rows", lambda *_args, **_kwargs: ())
    monkeypatch.setattr(migrations, "_read_table_rows", lambda *_args, **_kwargs: ())
    monkeypatch.setattr(migrations, "read_function_rows", lambda *_args, **_kwargs: ())
    monkeypatch.setattr(migrations, "_read_view_rows", lambda *_args, **_kwargs: ())
    monkeypatch.setattr(migrations, "_read_grant_rows", lambda *_args, **_kwargs: ())
    monkeypatch.setattr(migrations, "_read_default_privilege_rows", lambda *_args, **_kwargs: ())

    snapshot = migrations.read_catalog_snapshot(connection)

    database_queries = [
        query for query in connection.cursor_instance.executions if "FROM pg_catalog.pg_database" in query
    ]
    assert len(database_queries) == 1
    assert snapshot.database == "knowledge_base"
    assert snapshot.environment == migrations._ENVIRONMENT_ROWS


def test_inventory_contains_manifest_ordered_baseline() -> None:
    """分片目录只由 manifest 排序，联合 DDL 仍保持唯一逻辑 baseline.sql 身份。"""

    identity = migrations.locked_migration_identity()
    manifest = baseline_resources.load_postgres_baseline_manifest_v2()
    resources = migrations.migration_files()
    _loaded_identity, sql = migrations._load_migration()

    assert _loaded_identity == identity
    assert identity.artifact_version == POSTGRES_BASELINE_ARTIFACT_VERSION
    assert identity.filename == "baseline.sql"
    assert [resource.name for resource in resources] == list(manifest.part_names)
    assert len(resources) > 1
    assert "COMMENT ON " not in sql
    assert "kb_control|kb_control_owner" in migrations.locked_catalog_snapshot().schemas


def test_import_package_busy_failure_code_matches_selected_contract() -> None:
    """初始 SQL 只返回当前合同登记的资料处理占用失败码，不保留旧抽象别名。"""

    expected = require_candidate_naming_profile(
        KNOWLEDGE_BASE_CONTRACT_VERSION,
    ).inbox_busy_reason_code
    _identity, sql = migrations._load_migration()

    assert f"|operation_failure_v1|failed_retryable|{expected}" in sql
    assert f"failure_code = '{expected}'" in sql
    assert "ingress_inbox_busy" not in sql


def test_empty_catalog_installs_the_baseline(monkeypatch: pytest.MonkeyPatch) -> None:
    """合法引导目录报告未初始化，并能一次执行建库基线。"""

    expected = _catalog_snapshot()
    empty = _empty_catalog_snapshot(expected)
    snapshots = [empty, expected]
    connection = _MigrationConnection()
    _identity, sql = migrations._load_migration()
    _prepare_runner(monkeypatch, expected=expected, snapshots=snapshots)
    monkeypatch.setattr(descriptions, "read_catalog_snapshot", lambda _connection: empty)
    assert descriptions.inspect_postgres_structure(connection).status == "uninitialized"

    result = migrations.apply_catalog_schema(connection)

    assert result.status == "applied"
    assert result.before == empty
    assert result.after == expected
    assert [query for query, _params in connection.executions].count(sql) == 1
    assert snapshots == []


def test_exact_final_catalog_is_a_no_op_and_reads_ddl_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """精确最终目录不执行 DDL，且基线字节只读取一次。"""

    expected = _catalog_snapshot()
    connection = _MigrationConnection()
    reads: list[str] = []
    original_read_bytes = Path.read_bytes
    migration_directory = Path(migrations.__file__).parent / "baseline"

    def record_read(path: Path) -> bytes:
        if path.parent == migration_directory and path.suffix == ".sql":
            reads.append(path.name)
        return original_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", record_read)
    _prepare_runner(monkeypatch, expected=expected, snapshots=[expected])

    result = migrations.apply_catalog_schema(connection)

    assert result.status == "no_op"
    assert reads == list(baseline_resources.load_postgres_baseline_manifest_v2().part_names)
    assert len(connection.executions) == 1
    assert "pg_advisory_xact_lock" in connection.executions[0][0]


def test_schema_owner_drift_is_rejected_without_ddl(monkeypatch: pytest.MonkeyPatch) -> None:
    """结构或引导身份的所有者漂移均拒绝，空业务目录不掩盖错误身份。"""
    expected = _catalog_snapshot()
    before = replace(expected, schemas=tuple(row.replace("kb_control_owner", "kb_catalog_owner")
                                            for row in expected.schemas))
    connection = _MigrationConnection()
    _prepare_runner(monkeypatch, expected=expected, snapshots=[before])
    monkeypatch.setattr(descriptions, "read_catalog_snapshot", lambda _connection: before)
    assert descriptions.inspect_postgres_structure(connection).status == "structure_drift"
    invalid_bootstrap = replace(_empty_catalog_snapshot(expected), database_owner="kb_catalog_owner")
    monkeypatch.setattr(descriptions, "read_catalog_snapshot", lambda _connection: invalid_bootstrap)
    assert descriptions.inspect_postgres_structure(connection).status == "structure_drift"
    with pytest.raises(migrations.PostgresCatalogMismatchError):
        migrations.apply_catalog_schema(connection)
    assert len(connection.executions) == 1


@pytest.mark.parametrize("catalog_state", ("partial", "mismatch", "unmanaged"))
def test_nonempty_nonfinal_catalog_fails_closed_before_ddl(
    catalog_state: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非受管对象、部分结构和身份不一致的目录均不可执行安装。"""

    expected = _catalog_snapshot()
    if catalog_state == "partial":
        before = replace(
            _empty_catalog_snapshot(expected),
            schemas=("kb_control|kb_control_owner", "public|pg_database_owner"),
        )
    elif catalog_state == "unmanaged":
        before = replace(_empty_catalog_snapshot(expected), unmanaged_objects=("large_object",))
        assert not migrations.is_bootstrap_catalog(before, expected=expected)
    else:
        prefix, _separator, _digest = expected.tables[0].rpartition("|sha256:")
        before = replace(expected, tables=(f"{prefix}|sha256:{_DIGEST_B}", *expected.tables[1:]))
    connection = _MigrationConnection()
    _identity, sql = migrations._load_migration()
    _prepare_runner(monkeypatch, expected=expected, snapshots=[before])

    with pytest.raises(migrations.PostgresCatalogMismatchError):
        migrations.apply_catalog_schema(connection)

    assert sql not in [query for query, _params in connection.executions]


def test_missing_baseline_directory_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """部署漏装基线目录时明确失败，不能回退到父目录扫描或旧单文件。"""

    monkeypatch.setattr(baseline_resources, "BASELINE_RESOURCE_ROOT", tmp_path / "missing")
    with pytest.raises(migrations.PostgresMigrationError, match="基线目录缺失|manifest 缺失"):
        migrations.locked_migration_identity()


def test_catalog_identity_digest_is_independent_of_catalog_query_order() -> None:
    """目录行按集合编码，数据库查询顺序与常量声明顺序不能改变联合摘要。"""

    snapshot = _catalog_snapshot()
    reordered = replace(
        snapshot,
        tables=tuple(reversed(snapshot.tables)),
        functions=tuple(reversed(snapshot.functions)),
        rls=tuple(reversed(snapshot.rls)),
    )
    identity = migrations.locked_migration_identity()

    assert migrations._catalog_snapshot_identity_digest(
        snapshot,
        identity=identity,
    ) == migrations._catalog_snapshot_identity_digest(
        reordered,
        identity=identity,
    )


def test_final_inventory_has_exact_tables_roles_and_owner_function_groups() -> None:
    """服务入口保持受控权限，内部调用者权限函数不对 owner 之外授权；表继续核对 RLS。"""

    application_interruption_functions = {
        "canonical_application_interruption_v1",
        "require_application_interruption_v1",
    }
    assert {row.split("|", 1)[0] for row in migrations._ROLE_ROWS} == {
        "kb_backup_reader",
        "kb_catalog_owner",
        "kb_control_owner",
        "kb_control_service",
        "kb_import_build_service",
        "kb_migrator",
        "kb_query_reader",
    }
    function_grants = baseline_resources.load_postgres_baseline_manifest_v2().function_grants
    assert "read_management_page_v1" in function_grants["control_service"]
    assert "read_management_page_v1" not in function_grants["query_reader"]
    assert "canonical_access_change_record_v1" not in function_grants["control_service"]
    assert application_interruption_functions.isdisjoint(function_grants["control_service"])
    internal_access_functions = {
        "commit_access_change_v1",
        "stage_access_change_v1",
        "access_change_has_remote_copy_v1",
        "queue_committed_access_change_v1",
        "require_evaluation_dataset_scope_v1",
        "lock_evaluation_definition_v1",
        "evaluation_sources_available_v1",
        "evaluation_content_retained_v1",
    }
    assert internal_access_functions.isdisjoint(
        function_grants["control_service"] | function_grants["import_build_service"] | function_grants["query_reader"]
    )
    snapshot = migrations.locked_catalog_snapshot()
    grants = set(snapshot.grants)
    externally_callable_functions = {
        identity.split("(", 1)[0]
        for row in grants
        for grantee, kind, identity, _privilege, _grantable, owner in (row.split("|"),)
        if kind == "FUNCTION" and grantee != owner
    }
    # 公开视图仅用这两个纯函数计算行身份，执行须保留查询者权限。
    invoker_projections = {"kb_catalog.published_file_unit_ref_v1", "kb_catalog.published_file_unit_digest_v1"}
    assert invoker_projections <= externally_callable_functions
    for row in snapshot.functions:
        identity, _separator, _digest = row.rpartition("|sha256:")
        name, owner, security_definer, configuration = identity.split("|", 3)
        assert owner == name.split(".")[0] + "_owner"
        assert security_definer in {"0", "1"} and 'search_path=""' in configuration
        if name in externally_callable_functions:
            assert security_definer == ("0" if name in invoker_projections else "1")
    for name in ("evaluation_definition", "evaluation_dataset", "evaluation_definition_object"):
        assert f"kb_control|{name}|kb_control_owner|1|1" in EXPECTED_RELATION_DIGESTS["tables"]
    assert not any("|TABLE|kb_control.evaluation_" in row and "|MAINTAIN|" not in row for row in grants)
    assert "read_evaluation_object_v1" in function_grants["query_reader"]
    assert "save_evaluation_objects_v1" not in function_grants["query_reader"]
    assert all(
        len(digest) == 64 and set(digest) <= set("0123456789abcdef")
        for digests in EXPECTED_RELATION_DIGESTS.values()
        for digest in digests.values()
    )


@pytest.mark.parametrize(
    ("field_name", "mutator", "needle"),
    (
        (
            "tables",
            lambda snapshot: snapshot.tables[1:],
            "kb_",
        ),
        (
            "functions",
            lambda snapshot: (
                snapshot.functions[0].rpartition("|sha256:")[0] + "|sha256:" + _DIGEST_B,
                *snapshot.functions[1:],
            ),
            "kb_",
        ),
        (
            "grants",
            lambda snapshot: (*snapshot.grants, "PUBLIC|SCHEMA|kb_catalog|USAGE|0|postgres"),
            "PUBLIC|SCHEMA|kb_catalog",
        ),
        (
            "role_memberships",
            lambda snapshot: tuple(
                "kb_catalog_owner|kb_migrator|1|0|1|postgres"
                if row == "kb_catalog_owner|kb_migrator|0|0|1|postgres"
                else row
                for row in snapshot.role_memberships
            ),
            "kb_catalog_owner",
        ),
        (
            "types",
            lambda _snapshot: ("kb_control|unexpected_state|e|kb_control_owner",),
            "unexpected_state",
        ),
    ),
)
def test_catalog_comparison_rejects_missing_or_unexpected_identity(
    field_name: str,
    mutator: Any,
    needle: str,
) -> None:
    """对象、授权、角色成员和独立类型的任何变化都不能成为 no-op。"""

    expected = _catalog_snapshot()
    actual = replace(expected, **{field_name: mutator(expected)})

    difference = migrations.compare_catalog_snapshot(expected, actual)

    assert not difference.is_empty
    assert any(needle in row for row in (*difference.missing, *difference.unexpected, *difference.mismatched))


def test_time_sensitive_functions_lock_utc_and_empty_search_path() -> None:
    """构建输入动作与操作状态读取把 UTC 纳入最终目录身份。"""

    function_prefixes = {
        row.rpartition("|sha256:")[0] for row in migrations.locked_catalog_snapshot().functions
    }
    utc_prefixes = {
        prefix
        for prefix in function_prefixes
        if prefix.startswith(
            (
                "kb_control.claim_build_attempt|",
                "kb_control.read_operation_status_v1|",
            )
        )
    }

    assert utc_prefixes == {
        'kb_control.claim_build_attempt|kb_control_owner|1|search_path="",timezone=UTC',
        'kb_control.read_operation_status_v1|kb_control_owner|1|search_path="",timezone=UTC',
    }


def test_migration_result_digest_reuses_the_loaded_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """迁移结果摘要不应再次读取文件，并应绑定同一次目录快照。"""

    snapshot = _catalog_snapshot()
    identity = migrations.locked_migration_identity()
    result = migrations.MigrationResult(
        status="no_op",
        identity=identity,
        before=snapshot,
        after=snapshot,
    )
    expected = migrations.migration_result_identity_digest(result)
    monkeypatch.setattr(
        migrations,
        "locked_migration_identity",
        lambda: pytest.fail("同一次迁移结果不得重新加载 DDL"),
    )

    assert migrations.migration_result_identity_digest(result) == expected


def test_sql_comment_changes_artifact_identity_without_requiring_calibration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """外层 SQL 注释只改变制品字节身份，不改变目录预期或引入现场依赖。"""
    identity, sql = migrations._load_migration()
    original_snapshot = migrations.locked_catalog_snapshot()
    original_digest = migrations.locked_catalog_identity_digest()
    changed_sql = sql + "\n-- 部署说明\n"
    changed_identity = replace(identity, sha256=hashlib.sha256(changed_sql.encode()).hexdigest())
    monkeypatch.setattr(migrations, "_load_migration", lambda: (changed_identity, changed_sql))

    assert migrations.locked_catalog_snapshot() == original_snapshot
    assert migrations.locked_catalog_identity_digest() != original_digest
