"""恢复回执与治理前置的真实判定；只替换数据库 I/O，不声明物理恢复已经运行。"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_contracts.deployment.storage.generation import StoragePhase
from agent_contracts.foundation.strict_json import dumps_canonical_json
from app.application.tasks.models import ExecutionRound, TaskOwner, TaskRun
from app.infrastructure.app_schema import ConversationSchemaError
from app.infrastructure.async_io import BoundedBlockingIoRunner
from app.infrastructure.postgres import PostgresDatabase, PostgresProfile, PostgresTransaction
from app.infrastructure.postgres.catalog import catalog_fingerprint
from app.infrastructure.storage.postgres_backup.contracts import PostgresBackupArtifact, PostgresRestoreSpec
from app.infrastructure.storage.recovery.postgres_governance import RecoveryGovernanceReceipt
from app.infrastructure.task_store.rows import outcome_payload, round_payload, task_payload
from app.schemas.time_calibration import TimeCalibrationSnapshot
from scripts.operations.application_schema import application_schema_bundles
from scripts.operations.storage_generation import service as generation_service
from scripts.operations.storage_generation.models import GenerationBinding, StorageGenerationState
from scripts.operations.storage_generation.restore_validation import require_restore_evidence
from scripts.operations.storage_generation.schema import collect_generation_binding
from scripts.operations.storage_generation.service import GovernancePaths, StorageGenerationService
from scripts.postgres_backup.service import _publish_restore


async def _candidate(tmp_path: Path) -> tuple[MagicMock, AsyncMock, GenerationBinding, dict[str, object]]:
    """由真实恢复发布者产生证据；I/O 提供空业务记录和当前域登记。"""
    connection = AsyncMock(spec=PostgresTransaction)
    connection.fetch_all.return_value = []
    connection.fetch_one.return_value = None
    observed_catalog = await catalog_fingerprint(connection, "app_core")
    database = MagicMock(spec=PostgresDatabase)
    database.profile = PostgresProfile(
        "candidate", "database", "generation", "app_ops", "localhost", "127.0.0.1", 5432,
        "fixture_test", "migration", "fixture-only-password", purpose="migration", sslmode="disable",
    )
    database.transaction.return_value.__aenter__.return_value = connection
    bundles = application_schema_bundles("production")
    schemas = {bundle.domain: (bundle.version, bundle.fingerprint) for bundle in bundles}
    row: dict[str, object] = {}

    async def fetch_all(statement: str, _parameters: object = ()) -> list[dict[str, object]]:
        if statement == "SELECT * FROM wb_upload.upload_maintenance":
            return [{"singleton": 1, "cleanup_revision": 0, "fence_epoch": 0, "active_operation_ref": None}]
        if statement.startswith("SELECT nspname FROM pg_catalog.pg_namespace"):
            return [{"nspname": domain} for domain in schemas]
        if "FROM app_ops.schema_versions v" in statement:
            return [{"domain": domain, "schema_version": version, "schema_fingerprint": fingerprint,
                     "storage_generation": "generation", "catalog_fingerprint": observed_catalog}
                    for domain, (version, fingerprint) in schemas.items()]
        return []

    async def fetch_one(statement: str, parameters: object = ()) -> dict[str, object] | None:
        if statement.startswith("SELECT active_operation_ref FROM upload_maintenance"):
            return {"active_operation_ref": None}
        if "FROM app_ops.database_identity" in statement:
            return {"instance_id": "candidate", "database_id": "database", "storage_generation": "generation",
                    "deployment_kind": "production", "state": "unpublished"}
        if "FROM app_ops.recovery_runs" in statement:
            return row if parameters == (row.get("recovery_ref"),) else None
        return None

    async def execute(statement: str, parameters: tuple[object, ...] = ()) -> int:
        if statement.startswith("INSERT INTO app_ops.recovery_runs"):
            row.update(zip(("recovery_ref", "backup_manifest_sha256", "governance_high_watermark", "started_at_us",
                            "verified_at_us", "evidence_manifest"), parameters, strict=True))
        return int(statement.startswith("UPDATE app_ops.database_identity"))

    connection.fetch_all.side_effect = fetch_all
    connection.fetch_one.side_effect = fetch_one
    connection.execute.side_effect = execute
    binding = await collect_generation_binding(
        database, deployment_kind="production", bundles=bundles, source="restored",
        source_digest="sha256:" + "a" * 64, state="unpublished",
    )
    artifact = PostgresBackupArtifact(
        tmp_path / "fixture.pgfull.aesgcm", "fixture-backup", "source", "database", "generation", 18, "123",
        "b" * 64, "c" * 64, 1, "a" * 64, 1,
    )
    governance = RecoveryGovernanceReceipt("sha256:" + "d" * 64, 1, "sha256:" + "e" * 64, 2, 0, 0)
    # 空库没有文件。使用同一模拟连接核验真实工作台清理、上传回执和校验查询。
    from unittest.mock import patch

    (tmp_path / "bound_files/uploads").mkdir(parents=True)
    with patch("scripts.postgres_backup.service.PostgresDatabase") as upload_database:
        upload_database.return_value.__aenter__.return_value = database
        await _publish_restore(
            database, asdict(governance), PostgresRestoreSpec(artifact, "candidate", tmp_path),
            published_state="unpublished", binding=binding,
        )
        assert upload_database.call_args.args[0].domain == "wb_upload"
    return database, connection, binding, row


@pytest.mark.parametrize("defect", (None, "other_candidate", "wrong_digest", "missing_workbench", "missing_format",
                                  "missing_body", "wrong_governance", "unverified"))
def test_adoption_requires_the_producers_complete_bound_receipt(tmp_path: Path, defect: str | None) -> None:
    """同一备份的其他候选、错误来源或不完整验证正文均不能借用接纳资格。"""
    async def scenario() -> None:
        _, connection, binding, row = await _candidate(tmp_path)
        if defect == "other_candidate":
            binding = binding.model_copy(update={"instance_ref": "other-candidate"})
            row["recovery_ref"] = binding.instance_ref
        elif defect == "wrong_digest":
            binding = binding.model_copy(update={"source_digest": "sha256:" + "f" * 64})
        elif defect in {"missing_workbench", "missing_format"}:
            evidence = row["evidence_manifest"]
            assert isinstance(evidence, bytes)
            document = json.loads(evidence)
            del document[defect.removeprefix("missing_")]
            row["evidence_manifest"] = dumps_canonical_json(document).encode()
        elif defect == "missing_body":
            row["evidence_manifest"] = None
        elif defect == "wrong_governance":
            row["governance_high_watermark"] = 3
        elif defect == "unverified":
            row["verified_at_us"] = None
        connection.execute.reset_mock()
        if defect is None:
            await require_restore_evidence(connection, binding)
        else:
            with pytest.raises(ValueError):
                await require_restore_evidence(connection, binding)
        connection.execute.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize("defect", ("ready", "extra_namespace"))
def test_adoption_rejects_candidate_storage_drift_before_state_publish(tmp_path: Path, defect: str) -> None:
    """完整回执不能豁免实例状态或受管命名空间漂移，接纳前保留原业务和宿主状态。"""
    async def scenario() -> None:
        database, connection, binding, _ = await _candidate(tmp_path)
        original: Callable[[str, object], Awaitable[dict[str, object] | None]] = connection.fetch_one.side_effect

        async def fetch_one(statement: str, parameters: object = ()) -> dict[str, object] | None:
            row = await original(statement, parameters)
            if defect == "ready" and "FROM app_ops.database_identity" in statement:
                assert row is not None
                row["state"] = "ready"
            return row

        connection.fetch_one.side_effect = fetch_one
        original_all: Callable[[str, object], Awaitable[list[dict[str, object]]]] = connection.fetch_all.side_effect

        async def fetch_all(statement: str, parameters: object = ()) -> list[dict[str, object]]:
            rows = await original_all(statement, parameters)
            if defect == "extra_namespace" and statement.startswith("SELECT nspname FROM pg_catalog.pg_namespace"):
                rows.append({"nspname": "unknown_role"})
            return rows

        connection.fetch_all.side_effect = fetch_all
        (tmp_path / "control").mkdir(mode=0o700)
        async with BoundedBlockingIoRunner(max_workers=1) as runner:
            service = StorageGenerationService(
                database=database, control_root=tmp_path / "control", runner=runner,
                governance=GovernancePaths(tmp_path / "deletions", tmp_path / "revocations", tmp_path / "key"),
                deployment_kind="production", upload_root=tmp_path / "uploads",
            )
            connection.execute.reset_mock()
            reason = "database_state_mismatch" if defect == "ready" else "schema_set_mismatch"
            assert binding.source_digest is not None
            with pytest.raises(generation_service.StorageGenerationOperationError, match=reason):
                await service.adopt_restored(expected_revision=0, source_digest=binding.source_digest)
            assert (await service.read_state()).phase is StoragePhase.EMPTY
            connection.execute.assert_not_awaited()

    asyncio.run(scenario())


def test_current_schema_with_old_round_result_stops_before_governance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """当前结构及完整回执不能覆盖旧结果 JSON；正式读路径拒绝后，治理和发布状态均未推进。"""
    async def scenario() -> None:
        database, connection, binding, _ = await _candidate(tmp_path)
        now = datetime(2026, 11, 1, tzinfo=UTC)
        run = TaskRun(
            task_ref="task", owner=TaskOwner(source="workbench", namespace="space", principal_id="principal"),
            request_key="request", input_digest="input", goal="校验轮次结果", created_at=now, updated_at=now,
            round=ExecutionRound(number=1, started_at=now, deadline_at=now + timedelta(seconds=60),
                                 time_calibration=TimeCalibrationSnapshot()),
        )
        outcome = json.loads(outcome_payload(run))
        outcome["result"] = {"answer": "旧格式结果"}
        task: dict[str, object] = {
            "task_ref": run.task_ref, "owner_source": run.owner.source, "owner_namespace": run.owner.namespace,
            "principal_id": run.owner.principal_id, "request_key": run.request_key, "input_digest": run.input_digest,
            "state": run.state.value, "revision": run.revision, "current_round": run.round.number,
            "claim_ref": None, "lease_expires_at": None, "payload_json": task_payload(run),
            "round_json": round_payload(run.round),
        }
        original: Callable[[str, object], Awaitable[list[dict[str, object]]]] = connection.fetch_all.side_effect

        async def fetch_all(statement: str, parameters: object = ()) -> list[dict[str, object]]:
            if statement.startswith("SELECT t.*,r.round_json FROM agent_tasks"):
                return [task]
            if statement.startswith("SELECT round_number,round_json,outcome_json FROM agent_task_rounds"):
                return [{"round_number": 1, "round_json": task["round_json"],
                         "outcome_json": dumps_canonical_json(outcome)}]
            return await original(statement, parameters)

        connection.fetch_all.side_effect = fetch_all
        checkpoint = MagicMock(side_effect=AssertionError("旧格式不得进入治理重放"))
        monkeypatch.setattr(generation_service, "recovery_governance_checkpoint", checkpoint)
        (tmp_path / "control").mkdir(mode=0o700)
        async with BoundedBlockingIoRunner(max_workers=1) as runner:
            service = StorageGenerationService(
                database=database, control_root=tmp_path / "control", runner=runner,
                governance=GovernancePaths(tmp_path / "deletions", tmp_path / "revocations", tmp_path / "key"),
                deployment_kind="production", upload_root=tmp_path / "uploads",
            )
            prepared = StorageGenerationState(revision=1, phase=StoragePhase.PREPARED, prepared=binding)
            service.state_repository.compare_and_swap(expected_revision=0, next_state=prepared)
            connection.execute.reset_mock()
            with pytest.raises(ConversationSchemaError) as failure:
                await service.promote_prepared(expected_revision=1)
            assert str(failure.value.__cause__) == "task_snapshot_invalid"
            checkpoint.assert_not_called()
            assert await service.read_state() == prepared
            assert all(call.args[0].startswith("SET LOCAL search_path=") for call in connection.execute.await_args_list)

    asyncio.run(scenario())
