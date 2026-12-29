"""验证知识合同基线、锁定 DDL 与数据库迁移执行身份的端到端绑定。"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace

import pytest

import knowledge_base.adapters.postgres.database_migration as adapter_module
import knowledge_base.domain.foundation.version as version_contract
from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.adapters.postgres.database_migration import PostgresDatabaseMigrationAdapter
from knowledge_base.adapters.postgres.migrations import MigrationIdentity
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
from knowledge_base.domain.governance.control import DatabaseMigrationBindingV1
from tests.unit.knowledge_base._version_test_support import (
    FOREIGN_DOCUMENT_VERSION,
    make_knowledge_contract_baseline,
)

_SHA_A = "sha256:" + "a" * 64
_SHA_B = "sha256:" + "b" * 64
_LAUNCHER_BINDING_RECORD = "sha256:" + "d" * 64
_PROJECT_IMAGE_VERIFICATION_RECORD = "sha256:" + "e" * 64
_PROJECT_IMAGE_MANIFEST = "sha256:" + "f" * 64
_TEST_SELECTED_BASELINE = make_knowledge_contract_baseline(_SHA_A, _SHA_B)
_LOCKED_CATALOG_DIGEST = b"d" * 32


@pytest.fixture(autouse=True)
def _select_test_contract_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """使迁移用例不依赖工作树当时的发布选择。"""

    monkeypatch.setattr(
        version_contract,
        "selected_knowledge_base_contract_version_v1",
        lambda: _TEST_SELECTED_BASELINE.document_version,
    )


def _binding(
    *,
    baseline: KnowledgeContractBaselineV1 = _TEST_SELECTED_BASELINE,
    ddl_sha256: str = _SHA_A,
    locked_catalog_identity_digest: bytes = _LOCKED_CATALOG_DIGEST,
    launcher_binding_record_digest: str = _LAUNCHER_BINDING_RECORD,
    project_image_verification_record_digest: str = _PROJECT_IMAGE_VERIFICATION_RECORD,
    project_image_manifest_digest: str = _PROJECT_IMAGE_MANIFEST,
) -> DatabaseMigrationBindingV1:
    """以显式知识合同基线、宿主认证记录和迁移发布身份构造输入。"""

    return DatabaseMigrationBindingV1(
        version_baseline=baseline,
        migration_artifact_version="v0.0.3",
        migration_filename="baseline.sql",
        ddl_sha256=ddl_sha256,
        locked_catalog_identity_digest=locked_catalog_identity_digest,
        launcher_binding_record_digest=launcher_binding_record_digest,
        project_image_verification_record_digest=project_image_verification_record_digest,
        project_image_manifest_digest=project_image_manifest_digest,
    )


@dataclass(frozen=True, slots=True)
class _AppliedResult:
    """只提供 database migration adapter 实际消费的迁移结果字段。"""

    status: str
    identity: MigrationIdentity


@dataclass(frozen=True, slots=True)
class _SyncedResult:
    """结构 no-op 与说明实际更新分别返回。"""

    structure: _AppliedResult
    description_digest: str = "sha256:" + "d" * 64
    applied_count: int = 3


class _Connection:
    """保留适配器外层事务边界，事务行为由真实 PostgreSQL 场景另行验证。"""

    def transaction(self) -> nullcontext[None]:
        return nullcontext()


def test_adapter_rejects_unselected_baseline_before_locked_ddl_or_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未被发布选择的版本不能触发 DDL 读取、Secret、DNS 或数据库访问。"""

    expected_calls: list[None] = []
    open_calls: list[PostgresCredentialProfileV1] = []

    def observe_expected() -> MigrationIdentity:
        expected_calls.append(None)
        return MigrationIdentity("v0.0.3", "baseline.sql", "a" * 64)

    @contextmanager
    def observe_open(
        profile: PostgresCredentialProfileV1,
        *,
        endpoints: KnowledgeServiceEndpointsV1 | None,
    ) -> Iterator[object]:
        assert endpoints is None
        open_calls.append(profile)
        yield _Connection()

    monkeypatch.setattr(adapter_module, "locked_migration_identity", observe_expected)
    monkeypatch.setattr(adapter_module, "open_postgres_transaction_connection", observe_open)
    unselected_baseline = make_knowledge_contract_baseline(
        _SHA_A,
        _SHA_B,
        document_version=FOREIGN_DOCUMENT_VERSION,
    )

    with pytest.raises(RuntimeError, match="与发布选择不一致"):
        asyncio.run(PostgresDatabaseMigrationAdapter().migrate_database(_binding(baseline=unselected_baseline)))

    assert expected_calls == []
    assert open_calls == []


def test_adapter_rejects_locked_ddl_mismatch_before_database_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """组合层绑定与当前预期 DDL 不同即在迁移连接前失败。"""

    open_calls: list[PostgresCredentialProfileV1] = []

    @contextmanager
    def observe_open(
        profile: PostgresCredentialProfileV1,
        *,
        endpoints: KnowledgeServiceEndpointsV1 | None,
    ) -> Iterator[object]:
        assert endpoints is None
        open_calls.append(profile)
        yield _Connection()

    monkeypatch.setattr(
        adapter_module,
        "locked_migration_identity",
        lambda: MigrationIdentity("v0.0.3", "baseline.sql", "b" * 64),
    )
    monkeypatch.setattr(adapter_module, "open_postgres_transaction_connection", observe_open)

    with pytest.raises(RuntimeError, match="DDL 身份与已验证绑定不一致"):
        asyncio.run(PostgresDatabaseMigrationAdapter().migrate_database(_binding()))

    assert open_calls == []


def test_adapter_rejects_locked_catalog_mismatch_before_database_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """完整目录摘要换绑时不得读取迁移凭据。"""

    expected = MigrationIdentity("v0.0.3", "baseline.sql", "a" * 64)
    open_calls: list[PostgresCredentialProfileV1] = []

    @contextmanager
    def observe_open(
        profile: PostgresCredentialProfileV1,
        *,
        endpoints: KnowledgeServiceEndpointsV1 | None,
    ) -> Iterator[object]:
        assert endpoints is None
        open_calls.append(profile)
        yield _Connection()

    binding = _binding(locked_catalog_identity_digest=b"x" * 32)
    monkeypatch.setattr(adapter_module, "locked_migration_identity", lambda: expected)
    monkeypatch.setattr(
        adapter_module,
        "locked_catalog_identity_digest",
        lambda: _LOCKED_CATALOG_DIGEST,
    )
    monkeypatch.setattr(adapter_module, "open_postgres_transaction_connection", observe_open)

    with pytest.raises(RuntimeError, match="锁定 PostgreSQL 目录身份与已验证绑定不一致"):
        asyncio.run(PostgresDatabaseMigrationAdapter().migrate_database(binding))

    assert open_calls == []


def test_adapter_returns_the_exact_consumed_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """合同版本不同于 DDL 制品版本时，no-op 仍回带原绑定与目录摘要。"""

    binding = _binding()
    with pytest.raises(KnowledgeContractError, match="数据库迁移绑定 schema_version 无效"):
        replace(binding, schema_version=True)
    expected = MigrationIdentity("v0.0.3", "baseline.sql", "a" * 64)
    connection = _Connection()
    open_calls: list[PostgresCredentialProfileV1] = []
    apply_calls: list[object] = []

    @contextmanager
    def observe_open(
        profile: PostgresCredentialProfileV1,
        *,
        endpoints: KnowledgeServiceEndpointsV1 | None,
    ) -> Iterator[object]:
        assert endpoints is None
        open_calls.append(profile)
        yield connection

    def apply_schema(
        selected_connection: object, *, apply: bool, allow_initial: bool,
    ) -> _SyncedResult:
        assert apply and allow_initial
        apply_calls.append(selected_connection)
        return _SyncedResult(_AppliedResult(status="no_op", identity=expected))

    monkeypatch.setattr(adapter_module, "locked_migration_identity", lambda: expected)
    monkeypatch.setattr(
        adapter_module,
        "locked_catalog_identity_digest",
        lambda: _LOCKED_CATALOG_DIGEST,
    )
    monkeypatch.setattr(adapter_module, "open_postgres_transaction_connection", observe_open)
    monkeypatch.setattr(adapter_module, "sync_postgres_descriptions", apply_schema)
    monkeypatch.setattr(
        adapter_module,
        "migration_result_identity_digest",
        lambda _result: _LOCKED_CATALOG_DIGEST,
    )

    result = asyncio.run(PostgresDatabaseMigrationAdapter().migrate_database(binding))

    assert result.binding is binding
    assert result.applied is False
    assert result.description_changed_count == 3
    assert result.description_digest == bytes.fromhex("d" * 64)
    assert result.catalog_identity_digest == _LOCKED_CATALOG_DIGEST
    assert open_calls == [PostgresCredentialProfileV1.MIGRATOR]
    assert apply_calls == [connection]


def test_adapter_rejects_executed_identity_mismatch_before_rendering_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """迁移内核回报的实际 DDL 身份变化时，adapter 不得形成成功 DTO。"""

    expected = MigrationIdentity("v0.0.3", "baseline.sql", "a" * 64)
    changed = MigrationIdentity("v0.0.3", "baseline.sql", "b" * 64)

    @contextmanager
    def open_connection(
        profile: PostgresCredentialProfileV1,
        *,
        endpoints: KnowledgeServiceEndpointsV1 | None,
    ) -> Iterator[object]:
        assert profile is PostgresCredentialProfileV1.MIGRATOR
        assert endpoints is None
        yield _Connection()

    monkeypatch.setattr(adapter_module, "locked_migration_identity", lambda: expected)
    monkeypatch.setattr(
        adapter_module,
        "locked_catalog_identity_digest",
        lambda: _LOCKED_CATALOG_DIGEST,
    )
    monkeypatch.setattr(adapter_module, "open_postgres_transaction_connection", open_connection)
    monkeypatch.setattr(
        adapter_module,
        "sync_postgres_descriptions",
        lambda _connection, **_options: _SyncedResult(_AppliedResult(status="applied", identity=changed)),
    )

    with pytest.raises(RuntimeError, match="DDL 身份与已验证绑定不一致"):
        asyncio.run(PostgresDatabaseMigrationAdapter().migrate_database(_binding()))
