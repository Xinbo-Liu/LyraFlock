"""OCR 持久任务账本：短事务维护额度、逐图尝试及不可覆盖的结果历史。"""

from __future__ import annotations

import hashlib
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Literal, overload

from pydantic import TypeAdapter

from agent_contracts.foundation.image import ImageHeaderError, ImagePixelLimitError, image_dimensions
from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.knowledge.primitives import new_uuidv7_v1
from agent_contracts.plugins.models import PluginToolContribution, document_digest, parse_plugin_contribution
from agent_contracts.plugins.ocr import OCR_SCOPE
from agent_contracts.runtime.native_model import read_json_object
from app.infrastructure.postgres import (
    PostgresDatabase,
    PostgresRow,
    PostgresTransaction,
    datetime_from_microseconds,
    utc_microseconds,
)
from app.infrastructure.storage.governance import SystemArtifactPurgeReport
from app.infrastructure.storage.recovery.contracts import OcrDeletionRecord
from app.schemas.workbench import OcrLimits
from business_workbench.accounts import OperationActor
from business_workbench.ocr.contracts import (
    AttemptPage,
    AttemptView,
    BatchPage,
    BatchRequest,
    BatchSummary,
    BatchView,
    ImageView,
    OcrError,
    QuotaView,
)
from business_workbench.ocr.governance import record_digest
from business_workbench.ocr.journal import OcrDeletionJournal
from business_workbench.ocr.schema import SCHEMA_FINGERPRINT, STORAGE_VERSION
from business_workbench.ocr.storage_validation import interrupt_ocr_attempts
from business_workbench.storage_time import timestamp_microseconds
from internal_plugins.ocr.models import OcrExecutionSelection
from runtime_control.model_switch import admission_lock_key, scope_is_open

_ACTOR = TypeAdapter(OperationActor)
_LEASE_MICROSECONDS = 30_000_000
_PURGE_BATCH_SIZE = 20
type ResolveOcrExecution = Callable[[], Awaitable[tuple[PluginToolContribution, OcrExecutionSelection]]]


@overload
def _timestamp(value: int) -> str: ...


@overload
def _timestamp(value: None) -> None: ...


def _timestamp(value: int | None) -> str | None:
    return None if value is None else datetime_from_microseconds(value).isoformat().replace("+00:00", "Z")


def _attempt_view(row: PostgresRow) -> AttemptView:
    return AttemptView(attempt_ref=row["attempt_ref"], state=row["state"],
        created_at=_timestamp(row["created_at"]), started_at=_timestamp(row["started_at"]),
        finished_at=_timestamp(row["finished_at"]), failure_code=row["failure_code"],
        result_available=row["result_bytes"] > 0,
        selection=OcrExecutionSelection.model_validate(read_json_object(row["selection_json"])))


@dataclass(frozen=True, slots=True, repr=False)
class ClaimedImage:
    """消费者一次只读取一张已授权原图；资源不进入队列日志或模型参数。"""

    attempt_ref: str
    image_ref: str
    batch_ref: str
    actor: OperationActor
    binding: PluginToolContribution
    selection: OcrExecutionSelection
    media_type: str
    content: bytes
    queue_wait_ms: int | None


@dataclass(frozen=True, slots=True)
class OcrResultCommit:
    """结果事务实际提交的终态，或原尝试拒绝结果的原因。"""

    state: Literal["succeeded", "degraded", "failed"] | None
    reason: str | None


_RETRYABLE_ATTEMPT_STATES = ("failed", "cancelled")


async def pending_model_work(connection: PostgresTransaction, refs: list[str], *, changing_endpoint: bool) -> int:
    """排空在途尝试；换址另计仍可用旧快照提交或重试的工作，包括可恢复的批次。"""
    inflight = await connection.fetch_one(
        "SELECT count(*) AS n FROM attempt WHERE state IN ('queued','running') "
        "AND selection_json::jsonb #>> '{model,model_ref}' = ANY(%s)", (refs,))
    if inflight is None or type(inflight["n"]) is not int:
        raise ValueError("ocr_pending_count_unavailable")
    inflight_count: int = inflight["n"]
    if not changing_endpoint:
        return inflight_count
    # 普通重试取 ready 图片的最新尝试，草稿只有 pending/ready 图片仍可形成模型请求。
    retained = await connection.fetch_one("""
        SELECT
          (SELECT count(*) FROM image i JOIN attempt a ON a.attempt_ref=i.latest_attempt_ref
           WHERE i.state='ready' AND a.state=ANY(%s) AND a.selection_json::jsonb #>> '{model,model_ref}'=ANY(%s))
          + (SELECT count(*) FROM batch b WHERE b.submitted_at IS NULL
             AND b.selection_json::jsonb #>> '{model,model_ref}'=ANY(%s)
             AND EXISTS (SELECT 1 FROM image i WHERE i.batch_ref=b.batch_ref AND i.state IN ('pending','ready'))) AS n
        """, (list(_RETRYABLE_ATTEMPT_STATES), refs, refs))
    if retained is None or type(retained["n"]) is not int:
        raise ValueError("ocr_retained_count_unavailable")
    retained_count: int = retained["n"]
    return inflight_count + retained_count


class OcrConsumerBusy(OcrError):
    """已占用的有效租约。等待时长只用于安排一次复核，不代表授权接管。"""

    def __init__(self, remaining_us: int) -> None:
        super().__init__("ocr_consumer_busy", 503)
        self.retry_seconds = min(remaining_us, _LEASE_MICROSECONDS) / 1_000_000


class OcrStore:
    """队列状态以数据库为准；推理和上传网络读取均不持有本类事务。"""

    def __init__(self, database: PostgresDatabase, journal: OcrDeletionJournal, *, limits: OcrLimits | None = None,
                 clock: Callable[[], float] = time.time, plugin_file: str = "") -> None:
        self.database, self.limits, self.clock = database, limits or OcrLimits(), clock
        self.journal = journal
        self.plugin_file = plugin_file

    async def _admit_model(self, connection: PostgresTransaction, selection: OcrExecutionSelection) -> None:
        scope = "ocr:" + selection.model.model_ref
        gate = await connection.fetch_one(
            "SELECT pg_try_advisory_xact_lock_shared(%s) AS allowed", (admission_lock_key(scope),)
        )
        if not gate or not gate["allowed"] or not scope_is_open(self.plugin_file, scope):
            raise OcrError("ocr_model_draining", 503)

    def now(self) -> int:
        """统一用 UTC 微秒记录持久期限，测试可注入同一时钟。"""
        return timestamp_microseconds(self.clock())

    async def astart(self) -> None:
        """核对结构并读取认证账本；只有取得消费者租约后才能重放恢复事实。"""
        await self.database.validate_schema(domain="wb_ocr", version=STORAGE_VERSION, fingerprint=SCHEMA_FINGERPRINT)
        await self.journal.astart()

    @asynccontextmanager
    async def _write(self) -> AsyncIterator[PostgresTransaction]:
        """同一事务锁保护额度和状态；推理、请求正文接收及图片头解析在锁外完成。"""
        async with self.database.transaction() as connection:
            await connection.lock("wb_ocr", "ledger")
            yield connection

    async def _quota(self, connection: PostgresTransaction, account: str, delta: int) -> None:
        """实例与账户预留同时提交；回收站不会提前归还任何已保存载荷。"""
        await connection.execute("INSERT INTO quota(account_ref,used_bytes) VALUES(%s,0) ON CONFLICT DO NOTHING",
                                 (account,))
        rows = await connection.fetch_all("SELECT account_ref,used_bytes FROM quota WHERE account_ref IN ('',%s)",
                                          (account,))
        if len(rows) != 2:
            raise RuntimeError("ocr_quota_ledger_inconsistent")
        for row in rows:
            limit = self.limits.account_bytes if row["account_ref"] else self.limits.instance_bytes
            if row["used_bytes"] + delta < 0:
                raise RuntimeError("ocr_quota_ledger_inconsistent")
            if delta > 0 and row["used_bytes"] + delta > limit:
                raise OcrError("ocr_quota_exceeded", 507)
        await connection.execute("UPDATE quota SET used_bytes=used_bytes+%s WHERE account_ref IN ('',%s)",
                                 (delta, account))

    async def _batch(self, connection: PostgresTransaction, reference: str, actor: OperationActor, *,
                     recycle: bool = False) -> PostgresRow:
        """所有正文和历史入口均显式绑定原账户与分区；管理员没有旁路。"""
        if OCR_SCOPE not in actor.scope_refs:
            raise OcrError("ocr_access_revoked", 403)
        row = await connection.fetch_one(
            "SELECT * FROM batch WHERE batch_ref=%s AND account_ref=%s AND partition_ref=%s",
            (reference, actor.account_ref, actor.authorization_space_ref))
        hidden = self.journal.hidden(reference, actor.account_ref, actor.authorization_space_ref)
        if row is None or ((row["deleted_at"] is not None or hidden) and not recycle):
            raise OcrError("ocr_not_found", 404)
        return row

    async def create(self, request: BatchRequest, actor: OperationActor,
                     resolve_execution: ResolveOcrExecution) -> BatchView:
        """新请求按当前输入限制预留容量；原请求按完整摘要读取批次，不重复受理。"""
        _ = self.journal.data
        if OCR_SCOPE not in actor.scope_refs:
            raise OcrError("ocr_access_revoked", 403)
        digest = document_digest(request.model_dump(mode="json"))
        async with self._write() as connection:
            previous = await connection.fetch_one(
                "SELECT batch_ref,request_digest FROM batch "
                "WHERE account_ref=%s AND partition_ref=%s AND request_ref=%s",
                (actor.account_ref, actor.authorization_space_ref, request.request_ref))
            if previous is not None:
                if previous["request_digest"] != digest:
                    raise OcrError("ocr_request_conflict")
                reference = previous["batch_ref"]
            else:
                if (len(request.images) > self.limits.max_images
                        or any(image.media_type not in self.limits.media_types
                               or image.size_bytes > self.limits.max_image_bytes
                               for image in request.images)):
                    raise OcrError("ocr_input_limits_invalid", 422)
                binding, selection = await resolve_execution()
                await self._admit_model(connection, selection)
                reference = new_uuidv7_v1()
                await self._quota(connection, actor.account_ref,
                                  sum(image.size_bytes + self.limits.result_bytes for image in request.images))
                await connection.execute(
                    "INSERT INTO batch(batch_ref,request_ref,account_ref,partition_ref,request_digest,"
                    "actor_json,created_at,binding_json,selection_json) "
                    "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)", (reference, request.request_ref, actor.account_ref,
                    actor.authorization_space_ref, digest, _ACTOR.dump_json(actor).decode(), self.now(),
                    dumps_canonical_json(binding.document(include_presentations=True)), selection.model_dump_json()))
                for position, image in enumerate(request.images):
                    await connection.execute(
                        "INSERT INTO image(image_ref,batch_ref,position,filename,media_type,size_bytes,state,"
                        "source_bytes,result_reserve) VALUES(%s,%s,%s,%s,%s,%s,'pending',%s,%s)",
                        (new_uuidv7_v1(), reference, position, image.filename, image.media_type, image.size_bytes,
                         image.size_bytes, self.limits.result_bytes))
        return await self.read_batch(reference, actor, recycle=True)

    async def read_batch(self, reference: str, actor: OperationActor, *, recycle: bool = False) -> BatchView:
        """核对原主体和回收状态后读取逐图元数据，不加载大载荷。"""
        async with self.database.transaction(read_only=True) as connection:
            batch = await self._batch(connection, reference, actor, recycle=recycle)
            images = await connection.fetch_all("SELECT * FROM image WHERE batch_ref=%s ORDER BY position",
                                                (reference,))
            attempts = await connection.fetch_all(
                "SELECT a.* FROM attempt a JOIN image i ON i.latest_attempt_ref=a.attempt_ref WHERE i.batch_ref=%s",
                (reference,))
        latest = {row["attempt_ref"]: _attempt_view(row) for row in attempts}
        deleted = batch["deleted_at"]
        return BatchView(batch_ref=reference, created_at=_timestamp(batch["created_at"]),
            selection=OcrExecutionSelection.model_validate(read_json_object(batch["selection_json"])),
            submitted_at=_timestamp(batch["submitted_at"]), deleted_at=_timestamp(deleted),
            recover_until=_timestamp(deleted + self.limits.recycle_seconds * 1000000) if deleted is not None else None,
            cancelled=batch["cancelled"], images=[ImageView(image_ref=row["image_ref"], filename=row["filename"],
                media_type=row["media_type"], size_bytes=row["size_bytes"], width=row["width"], height=row["height"],
                state=row["state"], failure_code=row["failure_code"],
                latest_attempt=latest.get(row["latest_attempt_ref"]))
                for row in images])

    async def list_batches(self, actor: OperationActor, *, recycle: bool = False,
                           after: str | None = None) -> BatchPage:
        """固定窗口读取元数据聚合；原图和识别正文始终不参与列表查询。"""
        if OCR_SCOPE not in actor.scope_refs:
            raise OcrError("ocr_access_revoked", 403)
        _ = self.journal.data
        async with self.database.transaction(read_only=True) as connection:
            rows = await connection.fetch_all(
                "SELECT b.batch_ref,b.created_at,b.deleted_at,COUNT(i.image_ref) AS image_count,"
                "COUNT(*) FILTER (WHERE a.state IN ('queued','running')) AS active_count,"
                "COUNT(*) FILTER (WHERE a.state IN ('succeeded','degraded')) AS completed_count,"
                "COUNT(*) FILTER (WHERE a.state IN ('failed','cancelled') OR i.state='failed') AS failed_count "
                "FROM batch b JOIN image i ON i.batch_ref=b.batch_ref "
                "LEFT JOIN attempt a ON a.attempt_ref=i.latest_attempt_ref "
                "WHERE b.account_ref=%s AND b.partition_ref=%s AND (b.deleted_at IS NOT NULL)=%s "
                "AND (%s::text IS NULL OR b.batch_ref<%s) "
                "GROUP BY b.batch_ref ORDER BY b.batch_ref DESC LIMIT 21",
                (actor.account_ref, actor.authorization_space_ref, recycle, after, after))
        return BatchPage(items=[BatchSummary(batch_ref=row["batch_ref"], created_at=_timestamp(row["created_at"]),
            deleted_at=_timestamp(row["deleted_at"]), image_count=row["image_count"], active_count=row["active_count"],
            completed_count=row["completed_count"], failed_count=row["failed_count"]) for row in rows[:20]
            if recycle or not self.journal.hidden(row["batch_ref"], actor.account_ref, actor.authorization_space_ref)],
            next_after_ref=rows[19]["batch_ref"] if len(rows) > 20 else None)

    async def quota(self, actor: OperationActor) -> QuotaView:
        """账户额度跨授权分区累计；分区变化不会清零已经保存的历史占用。"""
        if OCR_SCOPE not in actor.scope_refs:
            raise OcrError("ocr_access_revoked", 403)
        async with self.database.transaction(read_only=True) as connection:
            row = await connection.fetch_one("SELECT used_bytes FROM quota WHERE account_ref=%s", (actor.account_ref,))
        return QuotaView(account_used_bytes=0 if row is None else row["used_bytes"],
            account_limit_bytes=self.limits.account_bytes, max_images=self.limits.max_images,
            max_image_bytes=self.limits.max_image_bytes, max_pixels=self.limits.max_pixels,
            media_types=self.limits.media_types)

    async def image_content(self, batch_ref: str, image_ref: str, actor: OperationActor) -> tuple[bytes, str]:
        """仅提交者在原分区按需读取一张原图；软删除后立即拒绝。"""
        async with self.database.transaction(read_only=True) as connection:
            await self._batch(connection, batch_ref, actor)
            row = await connection.fetch_one("SELECT c.content,i.media_type FROM image_content c "
                "JOIN image i ON i.image_ref=c.image_ref WHERE i.image_ref=%s AND i.batch_ref=%s",
                (image_ref, batch_ref))
        if row is None:
            raise OcrError("ocr_not_found", 404)
        return row["content"], row["media_type"]

    async def attempts(self, batch_ref: str, image_ref: str, actor: OperationActor, *,
                       after: str | None = None) -> AttemptPage:
        """尝试历史单独分页，避免大量重试使整个批次页面无界膨胀。"""
        async with self.database.transaction(read_only=True) as connection:
            await self._batch(connection, batch_ref, actor)
            rows = await connection.fetch_all("SELECT a.* FROM attempt a JOIN image i ON i.image_ref=a.image_ref "
                "WHERE i.batch_ref=%s AND i.image_ref=%s AND (%s::text IS NULL OR a.attempt_ref<%s) "
                "ORDER BY a.attempt_ref DESC LIMIT 21", (batch_ref, image_ref, after, after))
        return AttemptPage(items=[_attempt_view(row) for row in rows[:20]],
                           next_after_ref=rows[19]["attempt_ref"] if len(rows) > 20 else None)

    async def result(self, batch_ref: str, image_ref: str, attempt_ref: str, actor: OperationActor) -> bytes:
        """访问历史成功结果不依赖当前引擎配置；尝试、原图和批次必须属于同一授权对象。"""
        async with self.database.transaction(read_only=True) as connection:
            await self._batch(connection, batch_ref, actor)
            row = await connection.fetch_one("SELECT r.content FROM result r "
                "JOIN attempt a ON a.attempt_ref=r.attempt_ref JOIN image i ON i.image_ref=a.image_ref "
                "WHERE i.batch_ref=%s AND i.image_ref=%s AND a.attempt_ref=%s", (batch_ref, image_ref, attempt_ref))
        if row is None:
            raise OcrError("ocr_not_found", 404)
        content = row["content"]
        if not isinstance(content, bytes):
            raise RuntimeError("ocr_stored_result_invalid")
        return content

    async def reject_upload(self, batch_ref: str, image_ref: str, actor: OperationActor, code: str) -> None:
        """单张坏图保留失败元数据并释放未采用载荷额度，其余图片仍可提交。"""
        async with self._write() as connection:
            await self._batch(connection, batch_ref, actor)
            row = await connection.fetch_one("SELECT source_bytes,result_reserve FROM image "
                "WHERE batch_ref=%s AND image_ref=%s AND state='pending'", (batch_ref, image_ref))
            if row is None:
                return
            await self._quota(connection, actor.account_ref, -row["source_bytes"] - row["result_reserve"])
            await connection.execute("UPDATE image SET state='failed',failure_code=%s,source_bytes=0,result_reserve=0 "
                                     "WHERE image_ref=%s", (code, image_ref))

    async def upload(self, batch_ref: str, image_ref: str, content: bytes, actor: OperationActor) -> None:
        """请求已逐图有界读取；采用前再次检查归属、提交状态和本次尺寸。"""
        if not content or len(content) > self.limits.max_image_bytes:
            raise OcrError("ocr_image_size_mismatch", 422)
        media_type = "image/png" if content.startswith(b"\x89PNG\r\n\x1a\n") else "image/jpeg"
        # 有界头解析借用已有单线程执行器，恶意长标记串不阻塞事件循环，也不持有全局额度锁。
        try:
            width, height = await self.journal.runner.run(
                partial(image_dimensions, content, media_type, self.limits.max_pixels)
            )
        except ImagePixelLimitError as exc:
            raise OcrError("ocr_pixel_limit_exceeded", 422) from exc
        except ImageHeaderError as exc:
            raise OcrError("ocr_image_invalid", 422) from exc
        digest = hashlib.sha256(content).hexdigest()
        async with self._write() as connection:
            batch = await self._batch(connection, batch_ref, actor)
            row = await connection.fetch_one("SELECT * FROM image WHERE batch_ref=%s AND image_ref=%s",
                                              (batch_ref, image_ref))
            if row is None:
                raise OcrError("ocr_not_found", 404)
            if media_type != row["media_type"]:
                raise OcrError("ocr_image_invalid", 422)
            if row["state"] == "ready" and row["content_digest"] == digest:
                return
            if batch["submitted_at"] is not None or row["state"] != "pending":
                raise OcrError("ocr_upload_closed")
            if len(content) != row["size_bytes"] or len(content) > self.limits.max_image_bytes:
                raise OcrError("ocr_image_size_mismatch", 422)
            await connection.execute("INSERT INTO image_content VALUES(%s,%s)", (image_ref, content))
            await connection.execute(
                "UPDATE image SET state='ready',width=%s,height=%s,content_digest=%s WHERE image_ref=%s",
                (width, height, digest, image_ref))

    async def _enqueue(self, connection: PostgresTransaction, image_ref: str,
                       binding: PluginToolContribution, selection: OcrExecutionSelection, now: int) -> str:
        reference = new_uuidv7_v1()
        await connection.execute(
            "INSERT INTO attempt(attempt_ref,image_ref,state,binding_json,selection_json,created_at,result_bytes,"
            "reserved_bytes) VALUES(%s,%s,'queued',%s,%s,%s,0,%s)",
            (reference, image_ref, dumps_canonical_json(binding.document(include_presentations=True)),
             selection.model_dump_json(), now, self.limits.result_bytes))
        await connection.execute("UPDATE image SET latest_attempt_ref=%s,result_reserve=0 WHERE image_ref=%s",
                                 (reference, image_ref))
        return reference

    async def submit(self, reference: str, actor: OperationActor) -> None:
        """上传完成后使用批次受理快照入队；不重新读取默认模型或策略。"""
        async with self._write() as connection:
            batch = await self._batch(connection, reference, actor)
            if batch["submitted_at"] is not None:
                return
            binding = parse_plugin_contribution(read_json_object(batch["binding_json"]), include_presentations=True)
            selection = OcrExecutionSelection.model_validate(read_json_object(batch["selection_json"]))
            await self._admit_model(connection, selection)
            now = self.now()
            rows = await connection.fetch_all("SELECT * FROM image WHERE batch_ref=%s ORDER BY position", (reference,))
            for row in rows:
                if row["state"] == "ready":
                    await self._enqueue(connection, row["image_ref"], binding, selection, now)
                elif row["state"] == "pending":
                    await self._quota(connection, actor.account_ref, -row["source_bytes"] - row["result_reserve"])
                    await connection.execute("UPDATE image SET state='failed',"
                        "failure_code=COALESCE(failure_code,'ocr_content_missing'),"
                        "source_bytes=0,result_reserve=0 WHERE image_ref=%s", (row["image_ref"],))
            await connection.execute("UPDATE batch SET submitted_at=%s,cancelled=FALSE WHERE batch_ref=%s",
                                     (now, reference))

    async def retry(self, batch_ref: str, image_ref: str, actor: OperationActor,
                    resolve_execution: ResolveOcrExecution | None = None) -> str:
        """普通重试沿用原快照；显式重新识别解析新配置，两者均追加独立尝试。"""
        async with self._write() as connection:
            await self._batch(connection, batch_ref, actor)
            row = await connection.fetch_one("SELECT i.state,a.state AS attempt_state,a.binding_json,a.selection_json "
                "FROM image i "
                "LEFT JOIN attempt a ON a.attempt_ref=i.latest_attempt_ref WHERE i.image_ref=%s AND i.batch_ref=%s",
                (image_ref, batch_ref))
            if row is None:
                raise OcrError("ocr_not_found", 404)
            allowed = _RETRYABLE_ATTEMPT_STATES if resolve_execution is None else {
                "failed", "cancelled", "succeeded", "degraded"}
            if row["state"] != "ready" or row["attempt_state"] not in allowed:
                raise OcrError("ocr_retry_not_available")
            if resolve_execution is None:
                binding = parse_plugin_contribution(read_json_object(row["binding_json"]), include_presentations=True)
                selection = OcrExecutionSelection.model_validate(read_json_object(row["selection_json"]))
            else:
                binding, selection = await resolve_execution()
            await self._admit_model(connection, selection)
            await self._quota(connection, actor.account_ref, self.limits.result_bytes)
            reference = await self._enqueue(connection, image_ref, binding, selection, self.now())
            await connection.execute("UPDATE batch SET cancelled=FALSE WHERE batch_ref=%s", (batch_ref,))
            return reference

    async def cancel(self, reference: str, actor: OperationActor) -> tuple[str, ...]:
        """先持久终止待采用资格；正在执行的网络调用由消费者观察后取消。"""
        async with self._write() as connection:
            batch = await self._batch(connection, reference, actor)
            if batch["submitted_at"] is None:
                raise OcrError("ocr_batch_not_submitted")
            cancelled = await self._cancel(connection, reference, actor.account_ref, "ocr_cancelled")
            await connection.execute("UPDATE batch SET cancelled=TRUE WHERE batch_ref=%s", (reference,))
            return cancelled

    async def _cancel(self, connection: PostgresTransaction, reference: str, account: str,
                      code: str) -> tuple[str, ...]:
        """在同一事务释放额度并返回本次真正取消的尝试。"""
        rows = await connection.fetch_all("SELECT a.attempt_ref,a.reserved_bytes FROM attempt a "
            "JOIN image i ON a.image_ref=i.image_ref WHERE i.batch_ref=%s AND a.state IN ('queued','running')",
            (reference,))
        attempts = [row["attempt_ref"] for row in rows]
        if attempts:
            await self._quota(connection, account, -sum(row["reserved_bytes"] for row in rows))
            await connection.execute("UPDATE attempt SET state='cancelled',finished_at=%s,failure_code=%s,"
                "reserved_bytes=0 WHERE attempt_ref=ANY(%s::text[])",
                (self.now(), code, attempts))
        return tuple(attempts)

    async def acquire_consumer(self, owner: str) -> tuple[str, ...]:
        """租约阻止双消费者；接管只恢复未开始任务，中断中的旧尝试明确失败。"""
        from business_workbench.ocr.governance import replay_ocr_records

        async with self.journal.checkpoint() as checkpoint, self._write() as connection:
            now = self.now()
            lease = await connection.fetch_one("SELECT * FROM consumer WHERE singleton=1")
            if lease is None:
                raise OcrError("ocr_consumer_missing", 503)
            if lease["owner_ref"] is not None and lease["expires_at"] > now:
                raise OcrConsumerBusy(lease["expires_at"] - now)
            await replay_ocr_records(connection, checkpoint.data)
            await connection.execute("UPDATE consumer SET owner_ref=%s,expires_at=%s WHERE singleton=1",
                                     (owner, now + _LEASE_MICROSECONDS))
            return await interrupt_ocr_attempts(connection, now)

    async def renew_consumer(self, owner: str) -> None:
        """仅持有且尚未过期的消费者可以续租，失效租约不能原地复活。"""
        async with self._write() as connection:
            now = self.now()
            changed = await connection.execute("UPDATE consumer SET expires_at=%s WHERE singleton=1 "
                "AND owner_ref=%s AND expires_at>%s", (now + _LEASE_MICROSECONDS, owner, now))
            if changed != 1:
                raise OcrError("ocr_consumer_lease_lost", 503)

    async def release_consumer(self, owner: str) -> None:
        """停止时只释放自己的租约，不撤销后来接管者的所有权。"""
        async with self._write() as connection:
            await connection.execute("UPDATE consumer SET owner_ref=NULL,expires_at=0 "
                                     "WHERE singleton=1 AND owner_ref=%s", (owner,))

    async def _require_consumer(self, connection: PostgresTransaction, owner: str) -> None:
        row = await connection.fetch_one("SELECT 1 FROM consumer WHERE singleton=1 AND owner_ref=%s AND expires_at>%s",
                                         (owner, self.now()))
        if row is None:
            raise OcrError("ocr_consumer_lease_lost", 503)

    async def claim(self, owner: str) -> ClaimedImage | None:
        """只为一个未开始尝试读取原图，不在历史查询中读取任何 BYTEA。"""
        async with self._write() as connection:
            await self._require_consumer(connection, owner)
            row = await connection.fetch_one("SELECT a.attempt_ref,a.binding_json,a.selection_json,a.created_at,"
                "i.image_ref,i.media_type,b.batch_ref,"
                "b.actor_json,c.content FROM attempt a JOIN image i ON i.image_ref=a.image_ref "
                "JOIN batch b ON b.batch_ref=i.batch_ref JOIN image_content c ON c.image_ref=i.image_ref "
                "WHERE a.state='queued' AND b.deleted_at IS NULL AND NOT b.cancelled ORDER BY a.attempt_ref LIMIT 1")
            if row is None:
                return None
            # 原文先拒绝重复键；身份仍沿用 JSON 严格模式解释枚举与集合。
            read_json_object(row["actor_json"])
            started = self.now()
            await connection.execute("UPDATE attempt SET state='running',started_at=%s WHERE attempt_ref=%s",
                                     (started, row["attempt_ref"]))
            queue_time = started - row["created_at"]
            return ClaimedImage(row["attempt_ref"], row["image_ref"], row["batch_ref"],
                _ACTOR.validate_json(row["actor_json"], strict=True),
                parse_plugin_contribution(read_json_object(row["binding_json"]), include_presentations=True),
                OcrExecutionSelection.model_validate(read_json_object(row["selection_json"])),
                row["media_type"], row["content"], queue_time // 1000 if queue_time >= 0 else None)

    async def defer_unstarted(self, reference: str, owner: str) -> None:
        """关闭屏障截住刚领取但尚未调用插件的尝试；保留预留，不能用于未知结果重放。"""
        async with self._write() as connection:
            await self._require_consumer(connection, owner)
            await connection.execute("UPDATE attempt SET state='queued',started_at=NULL "
                                     "WHERE attempt_ref=%s AND state='running'", (reference,))

    async def active(self, reference: str, owner: str) -> bool:
        """心跳复核在途尝试及删除、取消事实，拒绝过期拥有者继续采用结果。"""
        async with self.database.transaction(read_only=True) as connection:
            await self._require_consumer(connection, owner)
            row = await connection.fetch_one("SELECT b.batch_ref,b.account_ref,b.partition_ref "
                "FROM attempt a JOIN image i ON i.image_ref=a.image_ref "
                "JOIN batch b ON b.batch_ref=i.batch_ref WHERE a.attempt_ref=%s AND a.state='running' "
                "AND b.deleted_at IS NULL AND NOT b.cancelled", (reference,))
            return row is not None and not self.journal.hidden(
                row["batch_ref"], row["account_ref"], row["partition_ref"])

    async def finish(self, reference: str, owner: str, *, value: bytes | None,
                     degraded: bool = False, failure_code: str | None = None) -> OcrResultCommit:
        """调用方持当前账号授权检查点；数据库再次裁决取消、删除及消费者代次。"""
        if value is not None and not 0 < len(value) <= self.limits.result_bytes:
            raise OcrError("ocr_result_too_large", 502)
        async with self._write() as connection:
            await self._require_consumer(connection, owner)
            row = await connection.fetch_one("SELECT a.state,a.failure_code,a.reserved_bytes,"
                "b.account_ref,b.deleted_at,b.cancelled,b.batch_ref,b.partition_ref "
                "FROM attempt a JOIN image i ON i.image_ref=a.image_ref JOIN batch b ON b.batch_ref=i.batch_ref "
                "WHERE a.attempt_ref=%s", (reference,))
            if row is None:
                return OcrResultCommit(None, "ocr_attempt_missing")
            if row["state"] != "running":
                return OcrResultCommit(None, row["failure_code"] or "ocr_attempt_not_running")
            if row["deleted_at"] is not None or self.journal.hidden(
                row["batch_ref"], row["account_ref"], row["partition_ref"],
            ):
                return OcrResultCommit(None, "ocr_deleted")
            if row["cancelled"]:
                return OcrResultCommit(None, "ocr_cancelled")
            size = len(value) if value is not None else 0
            await self._quota(connection, row["account_ref"], size - row["reserved_bytes"])
            if value is not None:
                await connection.execute("INSERT INTO result VALUES(%s,%s)", (reference, value))
            state: Literal["succeeded", "degraded", "failed"] = (
                "failed" if value is None else "degraded" if degraded else "succeeded"
            )
            await connection.execute("UPDATE attempt SET state=%s,finished_at=%s,failure_code=%s,result_bytes=%s,"
                "reserved_bytes=0 WHERE attempt_ref=%s", (state, self.now(), failure_code, size, reference))
            return OcrResultCommit(state, failure_code)

    async def delete(self, reference: str, actor: OperationActor) -> tuple[str, ...]:
        """先保存删除事实再隐藏和取消；已保存载荷计入额度至清理，未完成尝试释放结果预留。"""
        async with self.journal.checkpoint() as checkpoint, self._write() as connection:
            row = await self._batch(connection, reference, actor, recycle=True)
            previous = self.journal.lookup(reference, actor.account_ref, actor.authorization_space_ref)
            if previous is not None and previous.purged:
                raise OcrError("ocr_not_found", 404)
            now = self.now()
            deleted = (previous.deleted_at if previous is not None and previous.restored_at is None
                       else datetime_from_microseconds(now if row["deleted_at"] is None else row["deleted_at"]))
            record = OcrDeletionRecord(reference, actor.account_ref, actor.authorization_space_ref, deleted)
            await checkpoint.record((record,), datetime_from_microseconds(now))
            cancelled = await self._cancel(connection, reference, actor.account_ref, "ocr_deleted")
            await connection.execute("UPDATE batch SET deleted_at=%s,cancelled=TRUE,governance_digest=%s "
                                     "WHERE batch_ref=%s",
                                     (utc_microseconds(deleted), record_digest(record), reference))
            return cancelled

    async def restore(self, reference: str, actor: OperationActor) -> None:
        """恢复不重新推理；外部确认失败时停止读取，重启后按认证账本裁决恢复状态。"""
        async with self.journal.checkpoint() as checkpoint:
            async with self._write() as connection:
                row = await self._batch(connection, reference, actor, recycle=True)
                record = self.journal.lookup(reference, actor.account_ref, actor.authorization_space_ref)
                if record is not None and record.purged:
                    raise OcrError("ocr_recycle_expired", 410)
                if row["deleted_at"] is None and (record is None or record.restored_at is not None):
                    return
                now = self.now()
                deleted = record.deleted_at if record is not None else datetime_from_microseconds(row["deleted_at"])
                if utc_microseconds(deleted) + self.limits.recycle_seconds * 1000000 <= now:
                    raise OcrError("ocr_recycle_expired", 410)
                restored = OcrDeletionRecord(reference, actor.account_ref, actor.authorization_space_ref,
                                            deleted, restored_at=datetime_from_microseconds(now))
                await connection.execute("UPDATE batch SET deleted_at=NULL,governance_digest=%s WHERE batch_ref=%s",
                                         (record_digest(restored), reference))
            await checkpoint.record((restored,), datetime_from_microseconds(now))

    async def _purge_batches(self, connection: PostgresTransaction, references: list[str]) -> None:
        """按账户归还待清理批次的图像、结果及预留字节，再级联删除这些批次。"""
        usage = await connection.fetch_all(
            """
            SELECT b.account_ref, SUM(
                (SELECT COALESCE(SUM(i.source_bytes+i.result_reserve),0) FROM image i WHERE i.batch_ref=b.batch_ref)
                + (SELECT COALESCE(SUM(a.result_bytes+a.reserved_bytes),0)
                   FROM attempt a JOIN image i ON i.image_ref=a.image_ref WHERE i.batch_ref=b.batch_ref)
            ) AS bytes
            FROM batch b WHERE b.batch_ref=ANY(%s::text[]) GROUP BY b.account_ref
            """, (references,),
        )
        for row in usage:
            await self._quota(connection, row["account_ref"], -int(row["bytes"]))
        await connection.execute("DELETE FROM batch WHERE batch_ref=ANY(%s::text[])", (references,))

    async def purge_expired(self, *, current_time: datetime) -> SystemArtifactPurgeReport:
        """每轮最多二十批；一次发布全部永久删除事实，避免逐图重写整本加密账本。"""
        async with self.journal.checkpoint() as checkpoint, self._write() as connection:
            now = utc_microseconds(current_time)
            rows = await connection.fetch_all("SELECT batch_ref,account_ref,partition_ref,deleted_at FROM batch "
                "WHERE deleted_at<=%s ORDER BY deleted_at,batch_ref LIMIT %s",
                (now - self.limits.recycle_seconds * 1_000_000, _PURGE_BATCH_SIZE + 1))
            records = tuple(OcrDeletionRecord(row["batch_ref"], row["account_ref"], row["partition_ref"],
                datetime_from_microseconds(row["deleted_at"]), purged=True) for row in rows[:_PURGE_BATCH_SIZE])
            if records:
                await checkpoint.record(records, datetime_from_microseconds(now))
                await self._purge_batches(connection, [record.batch_ref for record in records])
        return SystemArtifactPurgeReport(purged_count=len(records), overdue_remaining=len(rows) > len(records))
