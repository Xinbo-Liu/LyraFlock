"""用 PostgreSQL 验证代次发布的来源绑定、双账本、未发布状态与提交结果对账。"""

import asyncio
import json
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_contracts.deployment.postgres_roles import application_role_contracts
from agent_contracts.deployment.storage.generation import StoragePhase
from agent_contracts.plugins.models import PluginDeploymentBinding
from app.infrastructure.async_io import BoundedBlockingIoRunner
from app.infrastructure.postgres import PostgresDatabase, PostgresError
from app.infrastructure.postgres.connection import open_installation_transaction
from app.infrastructure.postgres.migration import install_database
from app.infrastructure.storage.postgres_backup.contracts import PostgresBackupArtifact, PostgresRestoreSpec
from app.infrastructure.storage.recovery.contracts import OcrDeletionRecord, TombstoneLedgerData
from app.infrastructure.storage.recovery.postgres_governance import recovery_governance_checkpoint
from app.infrastructure.storage.recovery.revocation_ledger import RevocationFacts, write_revocation_facts
from app.infrastructure.storage.recovery.tombstone_ledger import write_tombstone_ledger
from business_workbench.ocr.journal import OcrDeletionJournal
from business_workbench.ocr.storage_validation import validate_ocr_records
from business_workbench.ocr.store import OcrStore
from scripts.operations.storage_generation import service as service_module
from scripts.operations.storage_generation.models import StorageGenerationState
from scripts.operations.storage_generation.persistence import StorageStateConflict, StorageStateError
from scripts.operations.storage_generation.restore_validation import validate_current_records
from scripts.operations.storage_generation.service import (
    GovernancePaths,
    StorageGenerationOperationError,
    StorageGenerationService,
)
from scripts.postgres_backup.service import _publish_restore
from tests.ocr_test_support import ACTOR, accepted_execution, png, request
from tests.postgres_resources import PostgresTestResource
from tests.postgres_test_support import _postgres_event_loop_policy

pytestmark = [pytest.mark.integration, pytest.mark.anyio, pytest.mark.usefixtures("prevalidated_windows_private_acl")]

_SOURCE_DIGEST = "a" * 64


def _service(
    tmp_path: Path,
    databases: dict[str, PostgresDatabase],
    *,
    initialize_ledgers: bool = True,
) -> tuple[StorageGenerationService, PostgresDatabase, BoundedBlockingIoRunner]:
    profile = replace(databases["admin"].profile, max_size=1)
    database = PostgresDatabase(profile)
    control, uploads, governance = tmp_path / "control", tmp_path / "bound_files/uploads", tmp_path / "governance"
    for directory in (control, uploads, governance):
        directory.mkdir(mode=0o700, parents=True)
    key_file = governance / "governance.key"
    key = os.urandom(32)
    key_file.write_bytes(key)
    key_file.chmod(0o600)
    paths = GovernancePaths(governance / "deletions.aesgcm", governance / "revocations.aesgcm", key_file)
    if initialize_ledgers:
        now = datetime.now(UTC)
        write_tombstone_ledger(paths.deletion_ledger, key, TombstoneLedgerData(
            now, now, (), database_id=profile.database_id, storage_generation=profile.storage_generation,
        ), replace_existing=False)
        write_revocation_facts(
            paths.revocation_ledger,
            key,
            RevocationFacts(profile.database_id, profile.storage_generation, 0, ()),
            initialize=True,
        )
    runner = BoundedBlockingIoRunner(max_workers=1)
    return (
        StorageGenerationService(
            database=database,
            control_root=control,
            governance=paths,
            deployment_kind="workbench",
            runner=runner,
            upload_root=uploads,
        ),
        database,
        runner,
    )


async def _unpublished_source(service: StorageGenerationService, database: PostgresDatabase) -> None:
    """实际生成治理与数据校验回执；来源制品是合成输入，本例不证明物理恢复。"""
    from business_workbench.ocr.governance import replay_ocr_records

    async with database.transaction() as connection:
        await connection.execute("UPDATE app_ops.database_identity SET state='unpublished' WHERE singleton=1")
    binding = await service._collect("restored", "sha256:" + _SOURCE_DIGEST, state="unpublished")
    async with database.transaction(read_only=True) as connection:
        await validate_current_records(connection, service.deployment_kind)
    assert service.upload_root is not None
    root = service.upload_root.parents[1]
    artifact = PostgresBackupArtifact(
        root / "fixture.pgfull.aesgcm", "fixture-backup", "fixture-source", database.profile.database_id,
        database.profile.storage_generation, 18, "123", "b" * 64, "c" * 64, 1, _SOURCE_DIGEST, 1,
    )
    async with recovery_governance_checkpoint(
        database, ledger_path=service.governance.deletion_ledger, key_file=service.governance.key_file,
        revocation_path=service.governance.revocation_ledger, runner=service.runner,
        replay_additional_deletions=replay_ocr_records,
    ) as governance:
        await _publish_restore(
            database, asdict(governance), PostgresRestoreSpec(artifact, binding.instance_ref, root),
            published_state="unpublished", binding=binding,
        )


@pytest.fixture
async def candidate(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase],
) -> AsyncIterator[StorageGenerationService]:
    """每例持有独立的未发布恢复候选、真实回执和外部账本。"""
    service, database, runner = _service(tmp_path, postgres_test_databases)
    async with runner, database:
        await _unpublished_source(service, database)
        yield service


def test_empty_install_initializes_one_unpublished_database_and_ledgers(
    tmp_path: Path,
    postgres_test_binding: PostgresTestResource,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一首装依次跨越五个中断点；数据库和每本账本只创建一次，其他意图不能接管。"""
    async def scenario() -> None:
        profiles = dict(postgres_test_binding.profiles)
        admin = PostgresDatabase(profiles["admin"])
        service, database, runner = _service(tmp_path, {"admin": admin}, initialize_ledgers=False)
        service.roles = {role: profiles["admin" if role == "migration" else role].user
                         for role in application_role_contracts("workbench")}
        deployments = (PluginDeploymentBinding("sample", "sample_v1"),)
        stages = ("before_database", "database", "deletion", "revocation", "prepared")
        pending = list(stages)
        calls: dict[str, int] = {}
        persist = service.state_repository.compare_and_swap

        def interrupt(stage: str) -> None:
            calls[stage] = calls.get(stage, 0) + 1
            if pending and pending[0] == stage:
                pending.pop(0)
                raise StorageStateError("interrupted_" + stage)

        def interrupt_install[**P](install: Callable[P, Awaitable[None]]) -> Callable[P, Awaitable[None]]:
            async def wrapped(*args: P.args, **kwargs: P.kwargs) -> None:
                interrupt("before_database")
                await install(*args, **kwargs)
                interrupt("database")
            return wrapped

        def interrupt_after[**P](write: Callable[P, None], stage: str) -> Callable[P, None]:
            def wrapped(*args: P.args, **kwargs: P.kwargs) -> None:
                write(*args, **kwargs)
                interrupt(stage)
            return wrapped

        def publish(*, expected_revision: int, next_state: StorageGenerationState) -> StorageGenerationState:
            result = persist(expected_revision=expected_revision, next_state=next_state)
            if next_state.phase is StoragePhase.PREPARED:
                interrupt("prepared")
            return result

        monkeypatch.setattr(service_module, "install_database", interrupt_install(install_database))
        monkeypatch.setattr(service_module, "write_tombstone_ledger",
                            interrupt_after(write_tombstone_ledger, "deletion"))
        monkeypatch.setattr(service_module, "write_revocation_facts",
                            interrupt_after(write_revocation_facts, "revocation"))
        monkeypatch.setattr(service.state_repository, "compare_and_swap", publish)
        try:
            async with open_installation_transaction(admin.profile) as connection:
                for bundle in reversed(service.bundles):
                    await connection.execute(f"DROP SCHEMA IF EXISTS {bundle.domain} CASCADE")
            preserved: dict[Path, bytes] = {}
            owned_intent = None
            for stage in stages:
                current = await service.read_state()
                with pytest.raises(StorageStateError, match="^interrupted_" + stage + "$"):
                    await service.prepare_empty_generation(expected_revision=current.revision,
                                                           plugin_deployments=deployments)
                current = await service.read_state()
                assert current.phase is (StoragePhase.PREPARED if stage == "prepared" else StoragePhase.PREPARING)
                for path in (service.governance.deletion_ledger, service.governance.revocation_ledger):
                    if path.exists():
                        raw = path.read_bytes()
                        assert preserved.get(path, raw) == raw
                        preserved[path] = raw
                if stage == "before_database":
                    owned_intent = current.preparation
                    assert owned_intent is not None
                    state_bytes = service.state_repository.state_path.read_bytes()
                    for changed in ("database", "ddl", "roles", "plugin"):
                        with monkeypatch.context() as change:
                            if changed == "database":
                                change.setattr(service, "database", PostgresDatabase(
                                    replace(database.profile, database_id="another_database")))
                            elif changed == "ddl":
                                change.setattr(service, "bundles", (
                                    replace(service.bundles[0], ddl=(*service.bundles[0].ddl, "SELECT 1")),
                                    *service.bundles[1:],
                                ))
                            elif changed == "roles":
                                change.setattr(service, "roles", {**service.roles, "app_core": "another_role"})
                            changed_plugins = (
                                (PluginDeploymentBinding("sample", "other_v1"),) if changed == "plugin" else deployments
                            )
                            with pytest.raises(StorageGenerationOperationError, match="preparation_inputs_changed"):
                                await service.prepare_empty_generation(expected_revision=current.revision,
                                                                       plugin_deployments=changed_plugins)
                        assert service.state_repository.state_path.read_bytes() == state_bytes
            prepared = await service.read_state()
            assert owned_intent is not None
            assert prepared.phase is StoragePhase.PREPARED and prepared.prepared is not None
            assert prepared.preparation is None and not pending
            assert calls == {"before_database": 2, "database": 1, "deletion": 1, "revocation": 1, "prepared": 1}
            assert prepared.prepared.database_id == database.profile.database_id
            assert set(prepared.prepared.schemas) == {bundle.domain for bundle in service.bundles}
            async with database.transaction(read_only=True) as connection:
                assert await connection.fetch_one("SELECT state,preparation_digest FROM app_ops.database_identity") == {
                    "state": "unpublished", "preparation_digest": owned_intent.digest,
                }
                policy = await connection.fetch_one(
                    "SELECT revision,configuration_json,modified_by FROM app_core.plugin_configuration_revisions "
                    "WHERE plugin_id='sample'",
                )
                assert policy is not None and policy["revision"] == 1 and policy["modified_by"] == "installation"
                assert json.loads(policy["configuration_json"]) == {"kind": "activation", "enabled": False}
            with pytest.raises(StorageGenerationOperationError):
                await service.prepare_empty_generation(expected_revision=prepared.revision)
            foreign_root = tmp_path / "other-control"
            foreign_root.mkdir(mode=0o700)
            foreign = StorageGenerationService(database=database, control_root=foreign_root,
                governance=service.governance, deployment_kind=service.deployment_kind,
                runner=runner, upload_root=service.upload_root, roles=service.roles)
            with pytest.raises(PostgresError, match="installation_already_exists"):
                await foreign.prepare_empty_generation(expected_revision=0, plugin_deployments=deployments)
            other = await foreign.read_state()
            assert other.preparation is not None and other.preparation.inputs_digest == owned_intent.inputs_digest
            with pytest.raises(StorageGenerationOperationError, match="preparation_receipt_mismatch"):
                await foreign.prepare_empty_generation(expected_revision=other.revision, plugin_deployments=deployments)
            assert {path: path.read_bytes() for path in preserved} == preserved
        finally:
            await database.aclose()
            await runner.aclose()

    with _postgres_event_loop_policy():
        asyncio.run(scenario())


async def test_restored_ocr_publication_preserves_payload_and_replays_newer_deletion(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase],
) -> None:
    """真实发布事务处理旧库快照；最新外部删除胜出，已开始尝试中断，未开始尝试保留。"""
    service, database, runner = _service(tmp_path, postgres_test_databases)
    journal = OcrDeletionJournal(service.governance.deletion_ledger, service.governance.key_file, runner,
        database_id=database.profile.database_id, storage_generation=database.profile.storage_generation)
    store = OcrStore(postgres_test_databases["wb_ocr"], journal)
    async with runner, database, store.database:
        await store.astart()
        batch = await store.create(request(3), ACTOR, accepted_execution)
        deleted = await store.create(request(), ACTOR, accepted_execution)
        for current in (batch, deleted):
            for image in current.images:
                await store.upload(current.batch_ref, image.image_ref, png(), ACTOR)
            await store.submit(current.batch_ref, ACTOR)
        await store.acquire_consumer("before_restore")
        completed = await store.claim("before_restore")
        assert completed is not None
        payload = b'{"storage_fixture":"preserved bytes"}'
        await store.finish(completed.attempt_ref, "before_restore", value=payload)
        interrupted = await store.claim("before_restore")
        assert interrupted is not None
        await database.astart()
        async with database.transaction() as connection:
            await connection.execute("INSERT INTO wb_identity.account VALUES "
                "(%s,'restore-member',%s,%s,'platform_admin',1,%s,%s,1,1,0,0)",
                (ACTOR.account_ref, ACTOR.organization_context_ref, ACTOR.department_ref,
                 ACTOR.authorization_space_ref, "$argon2id$v=19$m=19456,t=2,p=1$" + "a" * 22 + "$" + "b" * 43))
        await _unpublished_source(service, database)
        # 恢复验证完成后，外部删除账本再前进；正式发布必须重放这次新删除。
        now = datetime.now(UTC)
        async with journal.checkpoint() as checkpoint:
            await checkpoint.record((OcrDeletionRecord(deleted.batch_ref, ACTOR.account_ref,
                ACTOR.authorization_space_ref, now),), now)
        prepared = await service.adopt_restored(expected_revision=0, source_digest=_SOURCE_DIGEST)
        published = await service.promote_prepared(expected_revision=prepared.revision)
        assert published.phase is StoragePhase.ACTIVE
        assert published.active is not None
        async with database.transaction(read_only=True) as connection:
            await validate_ocr_records(connection)
            assert await connection.fetch_one("SELECT content FROM wb_ocr.result WHERE attempt_ref=%s",
                (completed.attempt_ref,)) == {"content": payload}
            assert await connection.fetch_one("SELECT state,failure_code FROM wb_ocr.attempt "
                "WHERE attempt_ref=%s", (interrupted.attempt_ref,)) == {
                    "state": "failed", "failure_code": "ocr_interrupted_unknown"}
            assert await connection.fetch_one(
                "SELECT COUNT(*) AS n FROM wb_ocr.attempt WHERE state='queued'") == {"n": 1}
            assert await connection.fetch_one("SELECT owner_ref,expires_at FROM wb_ocr.consumer") == {
                "owner_ref": None, "expires_at": 0}
            restored_delete = await connection.fetch_one(
                "SELECT deleted_at FROM wb_ocr.batch WHERE batch_ref=%s", (deleted.batch_ref,))
            assert restored_delete is not None and restored_delete["deleted_at"] is not None
        with pytest.raises(ValueError, match="ocr_restore_quota_invalid"):
            async with database.transaction() as connection:
                await connection.execute(
                    "UPDATE wb_ocr.quota SET used_bytes=used_bytes+1 WHERE account_ref=''")
                await validate_ocr_records(connection)


async def test_adoption_requires_current_revision_and_matching_receipt(candidate: StorageGenerationService) -> None:
    """同一未发布候选分别拒绝过期修订、来源不符和缺失的恢复回执。"""
    with pytest.raises(StorageStateConflict, match="revision"):
        await candidate.adopt_restored(expected_revision=1, source_digest=_SOURCE_DIGEST)
    assert (await candidate.read_state()).phase is StoragePhase.EMPTY
    with pytest.raises(StorageGenerationOperationError, match="postgres_generation_source_receipt_mismatch"):
        await candidate.adopt_restored(expected_revision=0, source_digest="b" * 64)
    assert (await candidate.read_state()).phase is StoragePhase.EMPTY
    async with candidate.database.transaction() as connection:
        await connection.execute("DELETE FROM app_ops.recovery_runs")
    with pytest.raises(StorageGenerationOperationError, match="postgres_generation_source_receipt_missing"):
        await candidate.adopt_restored(expected_revision=0, source_digest=_SOURCE_DIGEST)
    assert (await candidate.read_state()).phase is StoragePhase.EMPTY


@pytest.mark.parametrize(("change", "reason"), [
    pytest.param("UPDATE app_ops.database_identity SET state='ready'",
                 "postgres_generation_database_state_mismatch", id="already_ready"),
    pytest.param("ALTER TABLE app_core.conversations ADD COLUMN unexpected TEXT",
                 "postgres_generation_catalog_mismatch", id="catalog"),
    pytest.param("UPDATE app_ops.schema_versions SET storage_generation=storage_generation || '-other' "
                 "WHERE domain='app_core'", "postgres_generation_schema_identity_mismatch", id="schema_generation"),
])
async def test_adoption_rejects_drifted_database(
    candidate: StorageGenerationService, change: str, reason: str,
) -> None:
    """数据库状态、现场目录及代次登记漂移各在独立候选上产生对应拒绝。"""
    async with candidate.database.transaction() as connection:
        await connection.execute(change)
    with pytest.raises(StorageGenerationOperationError, match=reason):
        await candidate.adopt_restored(expected_revision=0, source_digest=_SOURCE_DIGEST)
    assert (await candidate.read_state()).phase is StoragePhase.EMPTY


async def test_publish_unknown_filesystem_outcome_reconciles_exact_database_receipt(
    candidate: StorageGenerationService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepared = await candidate.adopt_restored(
        expected_revision=0, source_digest=_SOURCE_DIGEST
    )
    original = candidate.state_repository.compare_and_swap

    def fail_active(*, expected_revision: int, next_state: StorageGenerationState) -> StorageGenerationState:
        if next_state.phase is StoragePhase.ACTIVE:
            raise StorageStateError("synthetic state publication interruption")
        return original(expected_revision=expected_revision, next_state=next_state)

    monkeypatch.setattr(candidate.state_repository, "compare_and_swap", fail_active)
    with pytest.raises(StorageStateError):
        await candidate.promote_prepared(expected_revision=prepared.revision)
    pending = await candidate.read_state()
    assert pending.phase is StoragePhase.PUBLISHING
    async with candidate.database.transaction(read_only=True) as connection:
        assert await connection.fetch_one("SELECT state FROM app_ops.database_identity") == {"state": "ready"}
        assert await connection.fetch_one("SELECT count(*) AS n FROM app_ops.publication_runs") == {"n": 1}
    monkeypatch.setattr(candidate.state_repository, "compare_and_swap", original)

    async def forbidden_repeat(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("已知提交不得重新撤销新登录")

    monkeypatch.setattr(service_module, "sanitize_workbench_restore_in_transaction", forbidden_repeat)
    result = await candidate.promote_prepared(expected_revision=pending.revision)
    assert result.phase is StoragePhase.ACTIVE


async def test_missing_latest_ledger_never_opens_candidate(
    candidate: StorageGenerationService,
) -> None:
    prepared = await candidate.adopt_restored(
        expected_revision=0, source_digest=_SOURCE_DIGEST
    )
    candidate.governance.revocation_ledger.unlink()
    with pytest.raises((ValueError, RuntimeError, OSError)):
        await candidate.promote_prepared(expected_revision=prepared.revision)
    async with candidate.database.transaction(read_only=True) as connection:
        assert await connection.fetch_one("SELECT state FROM app_ops.database_identity") == {
            "state": "unpublished"
        }
        assert await connection.fetch_one("SELECT count(*) AS n FROM app_ops.publication_runs") == {"n": 0}


async def test_discard_does_not_delete_database_or_original_source(
    candidate: StorageGenerationService,
) -> None:
    prepared = await candidate.adopt_restored(
        expected_revision=0, source_digest=_SOURCE_DIGEST
    )
    result = await candidate.discard_prepared(expected_revision=prepared.revision)
    assert result.phase is StoragePhase.EMPTY
    async with candidate.database.transaction(read_only=True) as connection:
        assert await connection.fetch_one("SELECT count(*) AS n FROM app_ops.recovery_runs") == {"n": 1}
        assert await connection.fetch_one("SELECT state FROM app_ops.database_identity") == {
            "state": "unpublished"
        }
    assert candidate.governance.deletion_ledger.is_file() and candidate.governance.revocation_ledger.is_file()
