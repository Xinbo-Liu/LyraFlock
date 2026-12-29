"""用 PostgreSQL 验证 OCR 批次、额度、消费者接管及删除账本恢复。"""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_contracts.plugins.models import PLUGIN_RESULT_MAX_BYTES, PluginToolContribution
from app.infrastructure.postgres import PostgresDatabase, PostgresUnavailableError
from app.schemas.workbench import OcrLimits
from business_workbench.account_contracts import AccountRole
from business_workbench.ocr.contracts import OcrError
from business_workbench.ocr.governance import replay_ocr_records
from business_workbench.ocr.journal import OcrDeletionJournal
from business_workbench.ocr.store import OcrConsumerBusy, OcrStore
from internal_plugins.ocr.models import OcrExecutionSelection
from tests.ocr_test_support import (
    ACTOR,
    BINDING,
    SELECTION,
    accepted_execution,
    opened,
    png,
    request,
)
from tests.postgres_test_support import reject_statement

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("prevalidated_windows_private_acl")]


async def test_batch_idempotency_partial_failure_and_immutable_attempt_history(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase],
) -> None:
    async with opened(tmp_path, postgres_test_databases["wb_ocr"]) as (store, _clock):
        from business_workbench.ocr.store import pending_model_work
        async def pending(changing_endpoint: bool) -> int:
            async with store.database.transaction(read_only=True) as tx:
                return await pending_model_work(tx, [SELECTION.model.model_ref], changing_endpoint=changing_endpoint)
        binding_reads = 0

        async def resolve_execution() -> tuple[PluginToolContribution, OcrExecutionSelection]:
            nonlocal binding_reads
            binding_reads += 1
            return await accepted_execution()

        body = request(3)
        first = await store.create(body, ACTOR, resolve_execution)
        assert await pending(True) == 1 and await pending(False) == 0
        admitted_limits = store.limits
        # 读取原批次不重新申请输入额度，新请求仍使用当前安装限制。
        store.limits = admitted_limits.model_copy(update={"max_images": 1})
        assert (await store.create(body, ACTOR, resolve_execution)).batch_ref == first.batch_ref
        with pytest.raises(OcrError, match="ocr_input_limits_invalid"):
            await store.create(request(3), ACTOR, resolve_execution)
        with pytest.raises(OcrError, match="ocr_request_conflict"):
            await store.create(body.model_copy(update={"images": body.images[:1]}), ACTOR, accepted_execution)
        with pytest.raises(OcrError, match="ocr_access_revoked"):
            await store.create(body, replace(ACTOR, scope_refs=frozenset()), resolve_execution)
        store.limits = admitted_limits
        image, bad, missing = first.images
        await store.upload(first.batch_ref, image.image_ref, png(), ACTOR)
        await store.upload(first.batch_ref, image.image_ref, png(), ACTOR)
        with pytest.raises(OcrError, match="ocr_image_invalid") as invalid:
            await store.upload(first.batch_ref, bad.image_ref, b"unreadable", ACTOR)
        assert invalid.value.status == 422
        await store.reject_upload(first.batch_ref, bad.image_ref, ACTOR, invalid.value.code)
        await asyncio.gather(*(store.submit(first.batch_ref, ACTOR) for _ in range(2)))
        assert binding_reads == 1
        ready = await store.read_batch(first.batch_ref, ACTOR)
        assert [item.failure_code for item in ready.images] == [None, "ocr_image_invalid", "ocr_content_missing"]
        assert (await store.quota(ACTOR)).account_used_bytes == len(png()) + PLUGIN_RESULT_MAX_BYTES
        await store.acquire_consumer("owner_a")
        claimed = await store.claim("owner_a")
        assert claimed is not None and claimed.image_ref == image.image_ref and claimed.content == png()
        await store.finish(claimed.attempt_ref, "owner_a", value=None, failure_code="ocr_engine_failed")
        assert (await store.quota(ACTOR)).account_used_bytes == len(png())
        with pytest.raises(OcrError, match="ocr_not_found"):
            await store.result(first.batch_ref, image.image_ref, claimed.attempt_ref, ACTOR)
        assert await pending(True) == 1 and await pending(False) == 0
        retried = await store.retry(first.batch_ref, image.image_ref, ACTOR)
        next_image = await store.claim("owner_a")
        assert next_image is not None and next_image.attempt_ref == retried
        assert next_image.selection == claimed.selection == first.selection == SELECTION
        assert (await store.finish(retried, "owner_a", value=b'{"text":"(1,234.00)"}')).state == "succeeded"
        attempts = await store.attempts(first.batch_ref, image.image_ref, ACTOR)
        assert [item.state for item in attempts.items] == ["succeeded", "failed"]
        assert await pending(True) == 0 and await pending(False) == 0
        with pytest.raises(OcrError, match="ocr_retry_not_available"):
            await store.retry(first.batch_ref, image.image_ref, ACTOR)
        assert await store.result(first.batch_ref, image.image_ref, retried, ACTOR) == b'{"text":"(1,234.00)"}'
        revised_selection = SELECTION.model_copy(update={"configuration_revision": 2,
            "parameters": SELECTION.parameters.model_copy(update={"max_new_tokens": 4096})})

        async def revised_execution() -> tuple[PluginToolContribution, OcrExecutionSelection]:
            return BINDING, revised_selection

        renewed = await store.retry(first.batch_ref, image.image_ref, ACTOR, revised_execution)
        renewed_image = await store.claim("owner_a")
        assert renewed_image is not None and renewed_image.attempt_ref == renewed
        assert renewed_image.selection == revised_selection
        await store.finish(renewed, "owner_a", value=b'{"text":"new attempt"}')
        history = (await store.attempts(first.batch_ref, image.image_ref, ACTOR)).items
        assert [item.selection for item in history] == [revised_selection, SELECTION, SELECTION]
        assert (await store.read_batch(first.batch_ref, ACTOR)).selection == SELECTION
        assert await store.result(first.batch_ref, image.image_ref, retried, ACTOR) == b'{"text":"(1,234.00)"}'
        for other in (replace(ACTOR, account_ref="account_b", role=AccountRole.PLATFORM_ADMIN),
                      replace(ACTOR, authorization_space_ref="partition_b")):
            with pytest.raises(OcrError, match="ocr_not_found"):
                await store.image_content(first.batch_ref, image.image_ref, other)
            assert not (await store.list_batches(other)).items
        assert await store.claim("owner_a") is None


async def test_quota_reservation_is_atomic_and_recycle_still_counts(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase],
) -> None:
    allowance = len(png()) + PLUGIN_RESULT_MAX_BYTES
    async with opened(tmp_path, postgres_test_databases["wb_ocr"],
                      limits=OcrLimits(account_bytes=allowance, instance_bytes=allowance * 2)) as (store, _clock):
        results = await asyncio.gather(
            *(store.create(request(), ACTOR, accepted_execution) for _ in range(2)), return_exceptions=True
        )
        successes = [item for item in results if not isinstance(item, BaseException)]
        failures = [item for item in results if isinstance(item, OcrError)]
        assert len(successes) == len(failures) == 1 and failures[0].code == "ocr_quota_exceeded"
        reference = successes[0].batch_ref
        # 已回收的数据库记录重登记时沿用首次删除时间，额度和恢复期限均属原批次。
        async with store.database.transaction() as connection:
            await connection.execute("UPDATE batch SET created_at=-1,deleted_at=0,cancelled=TRUE WHERE batch_ref=%s",
                                     (reference,))
        await store.delete(reference, ACTOR)
        assert (await store.quota(ACTOR)).account_used_bytes == allowance
        assert not (await store.list_batches(ACTOR)).items
        [recycled] = (await store.list_batches(ACTOR, recycle=True)).items
        assert recycled.batch_ref == reference and recycled.deleted_at == "1970-01-01T00:00:00Z"
        with pytest.raises(OcrError, match="ocr_recycle_expired"):
            await store.restore(reference, ACTOR)
        with pytest.raises(OcrError, match="ocr_quota_exceeded"):
            await store.create(request(), ACTOR, accepted_execution)


async def test_consumer_takeover_preserves_queue_and_refuses_late_results(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase],
) -> None:
    async with opened(tmp_path, postgres_test_databases["wb_ocr"]) as (store, clock):
        batch = await store.create(request(2), ACTOR, accepted_execution)
        for image in batch.images:
            await store.upload(batch.batch_ref, image.image_ref, png(), ACTOR)
        await store.submit(batch.batch_ref, ACTOR)
        await store.acquire_consumer("initial")
        unstarted = await store.claim("initial")
        assert unstarted is not None
        await store.defer_unstarted(unstarted.attempt_ref, "initial")
        deferred = (await store.attempts(batch.batch_ref, unstarted.image_ref, ACTOR)).items
        assert len(deferred) == 1 and deferred[0].attempt_ref == unstarted.attempt_ref
        assert deferred[0].state == "queued" and deferred[0].started_at is None
        reserved = 2 * (len(png()) + store.limits.result_bytes)
        assert (await store.quota(ACTOR)).account_used_bytes == reserved
        await store.release_consumer("initial")
        await store.acquire_consumer("old")
        running = await store.claim("old")
        assert running is not None and running.attempt_ref == unstarted.attempt_ref
        assert (await store.quota(ACTOR)).account_used_bytes == reserved
        with pytest.raises(OcrConsumerBusy) as busy:
            await store.acquire_consumer("new")
        assert busy.value.retry_seconds == 30
        current = (await store.read_batch(batch.batch_ref, ACTOR)).images[0].latest_attempt
        assert current is not None and current.state == "running"
        clock[0] += 31
        await store.acquire_consumer("new")
        previous = (await store.attempts(batch.batch_ref, running.image_ref, ACTOR)).items[0]
        assert previous.failure_code == "ocr_interrupted_unknown"
        queued = await store.claim("new")
        assert queued is not None and queued.image_ref != running.image_ref and queued.binding == BINDING
        with pytest.raises(OcrError, match="ocr_consumer_lease_lost"):
            await store.finish(running.attempt_ref, "old", value=b"late")
        await store.cancel(batch.batch_ref, ACTOR)
        await store.submit(batch.batch_ref, ACTOR)
        assert (await store.read_batch(batch.batch_ref, ACTOR)).cancelled
        assert await store.claim("new") is None
        rejected = await store.finish(queued.attempt_ref, "new", value=b"late")
        assert rejected.state is None and rejected.reason == "ocr_cancelled"
        assert (await store.quota(ACTOR)).account_used_bytes == 2 * len(png())


async def test_delete_restore_purge_and_old_database_replay(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase],
) -> None:
    async with opened(tmp_path, postgres_test_databases["wb_ocr"]) as (store, clock):
        batch = await store.create(request(), ACTOR, accepted_execution)
        await store.upload(batch.batch_ref, batch.images[0].image_ref, png(), ACTOR)
        await store.delete(batch.batch_ref, ACTOR)
        clock[0] += 1
        await store.restore(batch.batch_ref, ACTOR)
        restored = await store.read_batch(batch.batch_ref, ACTOR)
        assert restored.submitted_at is None and restored.images[0].latest_attempt is None
        await store.submit(batch.batch_ref, ACTOR)
        assert not (await store.read_batch(batch.batch_ref, ACTOR)).cancelled
        await store.acquire_consumer("owner")
        running = await store.claim("owner")
        assert running is not None
        await store.delete(batch.batch_ref, ACTOR)
        with pytest.raises(OcrError, match="ocr_not_found"):
            await store.read_batch(batch.batch_ref, ACTOR)
        rejected = await store.finish(running.attempt_ref, "owner", value=b"late")
        assert rejected.state is None and rejected.reason == "ocr_deleted"
        # 分别核对摘要已匹配但批次仍可见，以及批次已隐藏但尝试仍在队列的候选。
        async with store.database.transaction() as connection:
            await connection.execute("UPDATE batch SET deleted_at=NULL,cancelled=FALSE")
        async with store.journal.checkpoint() as checkpoint, store.database.transaction() as connection:
            await replay_ocr_records(connection, checkpoint.data)
        assert (await store.read_batch(batch.batch_ref, ACTOR, recycle=True)).deleted_at is not None
        async with store.database.transaction() as connection:
            await connection.execute("UPDATE attempt SET state='queued',reserved_bytes=120,finished_at=NULL")
            await connection.execute("UPDATE quota SET used_bytes=used_bytes+120")
        async with store.journal.checkpoint() as checkpoint, store.database.transaction() as connection:
            await replay_ocr_records(connection, checkpoint.data)
        assert (await store.quota(ACTOR)).account_used_bytes == len(png())
        clock[0] += 1
        await store.restore(batch.batch_ref, ACTOR)
        assert await store.claim("owner") is None
        current = (await store.read_batch(batch.batch_ref, ACTOR)).images[0].latest_attempt
        assert current is not None and current.state == "cancelled"
        retried = await store.retry(batch.batch_ref, batch.images[0].image_ref, ACTOR)
        async with store.journal.checkpoint() as checkpoint, store.database.transaction() as connection:
            await replay_ocr_records(connection, checkpoint.data)
        resumed = await store.claim("owner")
        assert resumed is not None and resumed.attempt_ref == retried
        clock[0] += 1
        await store.delete(batch.batch_ref, ACTOR)
        clock[0] += store.limits.recycle_seconds
        with pytest.raises(OcrError, match="ocr_recycle_expired"):
            await store.restore(batch.batch_ref, ACTOR)
        report = await store.purge_expired(current_time=datetime.fromtimestamp(clock[0], UTC))
        assert report.purged_count == 1 and not report.overdue_remaining
        assert (await store.quota(ACTOR)).account_used_bytes == 0
        assert not (await store.list_batches(ACTOR, recycle=True)).items
        fact = store.journal.lookup(batch.batch_ref, ACTOR.account_ref, ACTOR.authorization_space_ref)
        assert fact is not None and fact.purged


async def test_delete_write_ahead_survives_sql_rollback_and_reappears_in_recycle_on_restart(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase], monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with opened(tmp_path, postgres_test_databases["wb_ocr"]) as (store, _clock):
        batch = await store.create(request(), ACTOR, accepted_execution)
        await store.upload(batch.batch_ref, batch.images[0].image_ref, png(), ACTOR)
        with monkeypatch.context() as patch:
            reject_statement(patch, "UPDATE BATCH SET DELETED_AT")
            with pytest.raises(PostgresUnavailableError):
                await store.delete(batch.batch_ref, ACTOR)
        with pytest.raises(OcrError, match="ocr_governance_unavailable"):
            await store.read_batch(batch.batch_ref, ACTOR)
        restored = OcrStore(store.database, OcrDeletionJournal(store.journal.path, store.journal.key_file,
                            store.journal.runner, database_id=store.database.profile.database_id,
                            storage_generation=store.database.profile.storage_generation), clock=store.clock)
        await restored.astart()
        await restored.acquire_consumer("restarted")
        assert (await restored.list_batches(ACTOR, recycle=True)).items[0].batch_ref == batch.batch_ref
        with pytest.raises(OcrError, match="ocr_not_found"):
            await restored.image_content(batch.batch_ref, batch.images[0].image_ref, ACTOR)
        await restored.restore(batch.batch_ref, ACTOR)
        assert (await restored.image_content(batch.batch_ref, batch.images[0].image_ref, ACTOR))[0] == png()
