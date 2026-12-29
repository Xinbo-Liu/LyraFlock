"""应用各域的 DDL 原文字节身份和安装版本来源。"""

import asyncio
from hashlib import sha256
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_contracts.deployment.postgres_roles import ApplicationDeploymentKind, application_domains
from app.infrastructure.postgres import PostgresProfile, PostgresTransaction, migration
from app.infrastructure.postgres.schema import ddl_fingerprint
from business_workbench import uploads
from scripts.operations.application_schema import application_schema_bundles


def test_ddl_identity_preserves_literal_spaces_and_statement_order() -> None:
    """字面量内部空格与语句顺序都是制品内容，不能被排版归一化抹去。"""
    statements = ("CREATE TABLE sample(value TEXT DEFAULT 'A B')", "INSERT INTO sample DEFAULT VALUES")
    changed_literal = (statements[0].replace("'A B'", "'A  B'"), statements[1])
    assert ddl_fingerprint(statements) != ddl_fingerprint(changed_literal)
    assert ddl_fingerprint(statements) != ddl_fingerprint(tuple(reversed(statements)))


@pytest.mark.parametrize(("kind", "grant_failure"), (("production", False), ("workbench", False), ("production", True)))
def test_installation_registers_all_assembled_domains(
    monkeypatch: pytest.MonkeyPatch, kind: ApplicationDeploymentKind, grant_failure: bool,
) -> None:
    """逐域安装与整库授权共享事务；授权异常由事务边界接收，不在结构提交后执行。"""
    bundles = application_schema_bundles(kind)
    assert {bundle.domain for bundle in bundles} == set(application_domains(kind))
    for bundle in bundles:
        assert bundle.fingerprint == sha256("\n".join(bundle.ddl).encode("utf-8")).hexdigest(), bundle.domain
    connection = MagicMock(spec=PostgresTransaction)
    connection.fetch_one = AsyncMock(return_value=None)
    connection.fetch_all = AsyncMock(return_value=[])
    transaction = MagicMock()
    transaction.__aenter__.return_value = connection
    monkeypatch.setattr(migration, "open_installation_transaction", lambda _profile: transaction)
    synchronize = AsyncMock()
    monkeypatch.setattr(migration, "sync_application_descriptions", synchronize)
    profile = PostgresProfile(
        "candidate", "database", "generation", "app_ops", "localhost", "127.0.0.1", 5432,
        "fixture_test", "migration", "fixture-only-password", purpose="migration", sslmode="disable",
    )
    failure = RuntimeError("grant failed")

    async def finalize(actual: PostgresTransaction) -> None:
        assert actual is connection
        transaction.__aexit__.assert_not_awaited()
        synchronize.assert_not_awaited()
        if grant_failure:
            raise failure

    finalizer = AsyncMock(side_effect=finalize)
    operation = migration.install_database(profile, deployment_kind=kind, bundles=bundles, finalize=finalizer)
    if grant_failure:
        with pytest.raises(RuntimeError, match="grant failed"):
            asyncio.run(operation)
        assert transaction.__aexit__.call_args.args[1] is failure
    else:
        asyncio.run(operation)
        transaction.__aexit__.assert_awaited_once_with(None, None, None)
    finalizer.assert_awaited_once_with(connection)
    records = [call.args[1] for call in connection.execute.call_args_list
               if call.args[0].startswith("INSERT INTO app_ops.schema_versions")]
    assert [(row[0], row[1], row[2]) for row in records] == [
        (bundle.domain, bundle.version, bundle.fingerprint) for bundle in bundles
    ]
    synchronized = [] if grant_failure else [bundle.domain for bundle in bundles]
    assert [call.kwargs["domain"] for call in synchronize.call_args_list] == synchronized
    for bundle in bundles:
        connection.execute.assert_any_call(";\n".join(bundle.ddl))
        if not grant_failure:
            synchronize.assert_any_call(connection, profile=profile, domain=bundle.domain, version=bundle.version,
                                        fingerprint=bundle.fingerprint, apply=True)
    if kind == "workbench":
        upload = next(bundle for bundle in bundles if bundle.domain == "wb_upload")
        monkeypatch.setattr(uploads, "_STORAGE_VERSION", upload.version + 1)
        revised = next(bundle for bundle in application_schema_bundles(kind) if bundle.domain == "wb_upload")
        assert revised.version == upload.version + 1
        assert revised.ddl == upload.ddl and revised.fingerprint == upload.fingerprint
