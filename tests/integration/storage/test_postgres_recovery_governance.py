"""恢复候选必须重放当前外部事实，运行身份在整个恢复窗口无法提前读取。"""

import asyncio
from datetime import timedelta
from pathlib import Path

import pytest

from app.application.conversation.contracts import ConversationOperationAdmission, StoredConversation
from app.infrastructure.async_io import BoundedBlockingIoRunner
from app.infrastructure.postgres import PostgresDatabase, PostgresUnavailableError
from app.infrastructure.postgres.connection import open_installation_transaction
from app.infrastructure.storage.errors import StorageBackupIntegrityError
from app.infrastructure.storage.recovery.contracts import DeletionTombstone, TombstoneLedgerData
from app.infrastructure.storage.recovery.postgres_governance import recovery_governance_checkpoint
from app.infrastructure.storage.recovery.revocation_ledger import RevocationFacts, write_revocation_facts
from app.infrastructure.storage.recovery.tombstone_ledger import write_tombstone_ledger
from tests.integration.tasks.support import NOW, _stores
from tests.unit.host_runtime.knowledge_base.governance._application_deletion_result_test_support import _binding


@pytest.mark.usefixtures("prevalidated_windows_private_acl")
@pytest.mark.parametrize("recovery_role", ("core_maintenance", "admin"))
def test_recovery_replays_current_deletion_and_revocation_before_publication(
    postgres_test_databases: dict[str, PostgresDatabase], tmp_path: Path, recovery_role: str,
) -> None:
    async def scenario() -> None:
        runtime = postgres_test_databases["app_core"]
        async with _stores(runtime) as (store, _):
            await store.add_operation_conversation(
                StoredConversation(
                    conversation_id="conversation_test", authorization_space_ref="namespace_recovery_test_long",
                    context_snapshot_ref="context_test", context_snapshot_hash="context_hash_test",
                    audit_ref="audit_test", created_at=NOW, updated_at=NOW,
                ),
                ConversationOperationAdmission(
                    audit_ref="audit_test", run_ref="01991e44-1122-7111-8111-000000000001",
                    target_digest="sha256:" + "a" * 64, scenario_ref="01991e44-1122-7111-8111-000000000002",
                    identity_source="workbench", principal_id="user_test", auth_session_ref="session_test",
                    organization_context_ref="organization_test", original_deadline=NOW + timedelta(minutes=10),
                ),
            )
        maintenance = postgres_test_databases[recovery_role]
        await maintenance.astart()
        runner = BoundedBlockingIoRunner(max_workers=1)
        key = b"t" * 32
        key_file, ledger, revoked = tmp_path / "key", tmp_path / "deletions", tmp_path / "revocations"
        key_file.write_bytes(key)
        key_file.chmod(0o600)
        deleted_at = NOW + timedelta(seconds=1)
        write_tombstone_ledger(ledger, key, TombstoneLedgerData(
            deleted_at, deleted_at,
            (DeletionTombstone("conversation_test", "namespace_recovery_test_long", deleted_at),),
            database_id=maintenance.profile.database_id, storage_generation=maintenance.profile.storage_generation,
        ), replace_existing=False)
        facts = RevocationFacts(
            maintenance.profile.database_id, maintenance.profile.storage_generation, 1, (_binding(),),
        )
        write_revocation_facts(revoked, key, facts, initialize=True)
        try:
            with pytest.raises(StorageBackupIntegrityError, match="尚未开放"):
                async with recovery_governance_checkpoint(
                    maintenance, ledger_path=ledger, key_file=key_file, revocation_path=revoked, runner=runner,
                ):
                    pytest.fail("活动库不能进入恢复重放")
            # 准备和发布由控制面执行，不由被测的账本重放操作代做。
            async with open_installation_transaction(postgres_test_databases["admin"].profile) as connection:
                await connection.execute("UPDATE app_ops.database_identity SET state='unpublished'")
            async with recovery_governance_checkpoint(
                maintenance, ledger_path=ledger, key_file=key_file, revocation_path=revoked, runner=runner,
            ) as receipt:
                assert receipt.replayed_deletions == receipt.replayed_revocations == 1
                assert receipt.revocation_digest == facts.digest
                async with maintenance.transaction(read_only=True) as connection:
                    conversation = await connection.fetch_one(
                        "SELECT deleted_at FROM app_core.conversations WHERE conversation_id='conversation_test'"
                    )
                    assert conversation is not None and conversation["deleted_at"] is not None
                    count = await connection.fetch_one("SELECT count(*) AS count FROM app_core.knowledge_revocations")
                    assert count is not None and count["count"] == 1
                    identity = await connection.fetch_one("SELECT state FROM app_ops.database_identity")
                    assert identity is not None and identity["state"] == "unpublished"
                with pytest.raises(PostgresUnavailableError):
                    await runtime.astart()
                # 发布由恢复控制面显式执行；checkpoint没有提前打开读取。
                async with open_installation_transaction(postgres_test_databases["admin"].profile) as connection:
                    await connection.execute("UPDATE app_ops.database_identity SET state='ready'")
            await runtime.astart()
            async with runtime.transaction(read_only=True) as connection:
                count = await connection.fetch_one(
                    "SELECT count(*) AS count FROM conversations WHERE deleted_at IS NULL"
                )
                assert count is not None and count["count"] == 0
        finally:
            await runtime.aclose()
            await maintenance.aclose()
            await runner.aclose()

    asyncio.run(scenario())
