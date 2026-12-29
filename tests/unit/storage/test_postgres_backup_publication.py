"""用真实PG状态验证发布门禁；这里不替代独立物理恢复启动用例。"""

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_contracts.release_identity import APPLICATION_RELEASE_IDENTITY_DIGEST, APPLICATION_VERSION
from app.infrastructure.async_io import BoundedBlockingIoRunner
from app.infrastructure.postgres import PostgresDatabase, utc_microseconds
from app.infrastructure.storage.postgres_backup import (
    PostgresBackupArtifact,
    PostgresBackupError,
    PostgresRestoreReceipt,
    PostgresRestoreSpec,
    publish_restored_postgres_candidate,
)
from app.infrastructure.storage.postgres_backup.archive import canonical
from app.infrastructure.storage.recovery.contracts import TombstoneLedgerData
from app.infrastructure.storage.recovery.postgres_governance import recovery_governance_checkpoint
from app.infrastructure.storage.recovery.revocation_ledger import RevocationFacts, write_revocation_facts
from app.infrastructure.storage.recovery.tombstone_ledger import deletion_ledger_digest, write_tombstone_ledger

pytestmark = pytest.mark.integration


@pytest.mark.usefixtures("prevalidated_windows_private_acl")
@pytest.mark.parametrize("action", [
    "publish", "prepare", "no_state_change", "old_governance", "wrong_digest", "unchecked_governance",
])
def test_publication_holds_current_ledger_context_until_independent_ready_read(
    tmp_path: Path,
    postgres_admin_database: PostgresDatabase,
    action: str,
) -> None:
    """旧水位或错摘要在实际重放前拒绝；发布须核当前双账本，且独立状态回读仍持其锁。"""
    database = postgres_admin_database
    profile = database.profile
    ledger, revoked, key = tmp_path / "deletions", tmp_path / "revocations", tmp_path / "key"
    key.write_bytes(b"k" * 32)
    key.chmod(0o600)
    now = datetime(2026, 7, 1, tzinfo=UTC)
    deletions = TombstoneLedgerData(
        now, now, (), database_id=profile.database_id, storage_generation=profile.storage_generation,
    )
    revocations = RevocationFacts(profile.database_id, profile.storage_generation, 0, ())
    write_tombstone_ledger(ledger, b"k" * 32, deletions, replace_existing=False)
    write_revocation_facts(revoked, b"k" * 32, revocations, initialize=True)
    lock_paths = tuple(path.parent / ("." + path.name + ".update.lock") for path in (ledger, revoked))
    root = tmp_path / "candidate"
    root.mkdir()
    manifest = {
        "schema": "lyraflockPostgresFullBackup/v1",
        "release": {"version": APPLICATION_VERSION, "identity": APPLICATION_RELEASE_IDENTITY_DIGEST},
        "backup_ref": "test_backup",
        "created_at_us": 123,
        "source": {
            "instance_id": "previous_instance",
            "database_id": profile.database_id,
            "storage_generation": profile.storage_generation,
            "server_major": 18,
            "system_identifier": "123",
        },
        "freeze": {
            "governance_high_water": utc_microseconds(now) + int(action == "old_governance"),
            "governance_sha256": "sha256:" + "a" * 64 if action == "wrong_digest"
            else deletion_ledger_digest(deletions),
            "revocation_high_water": revocations.revision,
            "revocation_sha256": revocations.digest,
        },
        "files": [],
    }
    raw = canonical(manifest)
    (root / "manifest.json").write_bytes(raw)
    artifact = PostgresBackupArtifact(
        tmp_path / "not-used",
        "test_backup",
        "previous_instance",
        profile.database_id,
        profile.storage_generation,
        18,
        "123",
        "c" * 64,
        "d" * 64,
        1,
        hashlib.sha256(raw).hexdigest(),
        123,
    )
    spec = PostgresRestoreSpec(artifact, profile.instance_id, root)
    receipt = PostgresRestoreReceipt(
        "test_backup",
        profile.instance_id,
        profile.database_id,
        profile.storage_generation,
        artifact.manifest_sha256,
        "unpublished",
    )
    (root / "unpublished.json").write_text(
        json.dumps(
            {
                "schema": "lyraflockPostgresRestoreCandidate/v1",
                "instance_id": profile.instance_id,
                "database_id": profile.database_id,
                "storage_generation": profile.storage_generation,
                "source_backup_ref": "test_backup",
                "state": "unpublished",
            }
        )
    )
    events: list[str] = []

    @asynccontextmanager
    async def start(_spec: PostgresRestoreSpec) -> AsyncIterator[PostgresDatabase]:
        events.append("started")
        await database.astart()
        try:
            async with database.transaction() as connection:
                await connection.execute("UPDATE app_ops.database_identity SET state='unpublished'")
            yield database
        finally:
            await database.aclose()
            events.append("stopped")

    @asynccontextmanager
    async def governance(
        validate_checkpoint: Callable[[Mapping[str, object]], None],
    ) -> AsyncIterator[Mapping[str, object]]:
        events.append("governance_enter")
        try:
            if action == "unchecked_governance":
                yield {}
            else:
                async with (
                    BoundedBlockingIoRunner(max_workers=1) as runner,
                    recovery_governance_checkpoint(
                        database, ledger_path=ledger, key_file=key, revocation_path=revoked, runner=runner,
                        validate_checkpoint=validate_checkpoint,
                    ) as current,
                ):
                    yield asdict(current)
        finally:
            events.append("released")

    async def publish(candidate: PostgresDatabase, _current: Mapping[str, object]) -> None:
        assert events == ["started", "governance_enter"]
        assert all(path.exists() for path in lock_paths)
        events.append("publish")
        if action == "publish":
            async with candidate.transaction() as connection:
                await connection.execute("UPDATE app_ops.database_identity SET state='ready'")

    async def scenario() -> None:
        if action in {"publish", "prepare"}:
            result = await publish_restored_postgres_candidate(
                spec, receipt, start_candidate=start, latest_governance=governance, publish=publish,
                published_state="unpublished" if action == "prepare" else "ready",
            )
            assert result.state == ("unpublished" if action == "prepare" else "ready")
        else:
            expected_error = ("state_unconfirmed" if action == "no_state_change" else
                              "checkpoint_unverified" if action == "unchecked_governance" else "behind_backup")
            with pytest.raises(PostgresBackupError, match=expected_error):
                await publish_restored_postgres_candidate(
                    spec, receipt, start_candidate=start, latest_governance=governance, publish=publish
                )
        refused = action in {"old_governance", "wrong_digest", "unchecked_governance"}
        assert events == [
            "started",
            "governance_enter",
            *([] if refused else ["publish"]),
            "released",
            "stopped",
        ]
        assert not any(path.exists() for path in lock_paths)
        async with database, database.transaction(read_only=True) as connection:
            assert await connection.fetch_one("SELECT COUNT(*) AS n FROM app_ops.governance_receipts") == {
                "n": 0 if refused else 2,
            }

    asyncio.run(scenario())
