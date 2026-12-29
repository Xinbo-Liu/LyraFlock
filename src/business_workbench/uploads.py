"""持久化上传交接身份，流式接收并串行化副本发布与清理；资料处理事实仍从知识控制服务读取。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import stat
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, TypedDict

from agent_contracts.foundation.exceptions import await_owned_task, create_boundary_task, preserve_boundary_control_flow
from agent_contracts.knowledge.context import KnowledgeAudienceKind
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, require_uuidv7_v1
from app.application.conversation.knowledge_maintenance import ApplicationKnowledgeDeletionBindingV1
from app.application.tasks.upload_questions import UploadedVersion, UploadQuestionSources
from app.infrastructure.postgres import PostgresDatabase, PostgresRow, PostgresTransaction
from app.infrastructure.postgres.schema import ddl_fingerprint
from app.infrastructure.storage.governance import SystemArtifactPurgeReport
from business_workbench import upload_contracts, upload_files
from business_workbench.storage_time import microseconds_timestamp, timestamp_microseconds
from business_workbench.upload_contracts import (
    UploadDetails,
    UploadRequest,
    UploadView,
    new_reference,
    utc_text,
)
from business_workbench.upload_files import UploadError, complete_blocking, owned_upload_path
from business_workbench.upload_maintenance import (
    CLEANUP_DDL,
    UploadLogicalCleanupInventory,
    perform_cleanup,
    require_scope_allows_row,
)
from host_filesystem import durability
from host_filesystem.path_safety import has_redirect_path_component
from knowledge_base.domain.import_processing.imports import ImmutableImportPackageV1

_RETENTION_SECONDS = 24 * 60 * 60
_UPLOAD_QUOTA_BYTES = 8 * 1024**3
_FREE_RESERVE_BYTES = 64 * 1024**2
_CHUNK_BYTES = 1024 * 1024
_STORAGE_VERSION = 1
_QUEUE_PAGE_SIZE = 32
_EXPIRY_PAGE_SIZE = 100
_ANALYZING_UPLOADS = """WITH active AS MATERIALIZED (
    SELECT space_ref,object_refs::jsonb->>'source_ref' AS source_ref FROM upload WHERE state='analyzing'
) """
_UPLOAD_BLOCKED = """EXISTS (SELECT FROM active WHERE active.space_ref=u.space_ref
    AND (u.audience_kind='platform_public' OR active.source_ref=u.object_refs::jsonb->>'source_ref'))"""
POSTGRES_DDL: tuple[str, ...] = (
    """CREATE TABLE upload (
        upload_ref TEXT COLLATE "C" PRIMARY KEY, operation_ref TEXT COLLATE "C" NOT NULL UNIQUE,
        space_ref TEXT COLLATE "C" NOT NULL, account_ref TEXT COLLATE "C" NOT NULL,
        audience_kind TEXT COLLATE "C" NOT NULL CHECK(audience_kind IN ('organization_private','platform_public')),
        request_bytes BYTEA NOT NULL, object_refs TEXT COLLATE "C" NOT NULL,
        size_bytes BIGINT NOT NULL CHECK(size_bytes>=0),
        created_at BIGINT NOT NULL, expires_at BIGINT NOT NULL,
        state TEXT COLLATE "C" NOT NULL, revision BIGINT NOT NULL,
        confirmed_access_revision TEXT COLLATE "C" NOT NULL,
        content_digest TEXT COLLATE "C", failure_code TEXT COLLATE "C", receiver_ref TEXT COLLATE "C",
        receiver_expires_at BIGINT,
        manifest_bytes BYTEA,
        publication_ref TEXT COLLATE "C", publication_epoch BIGINT NOT NULL DEFAULT 0,
        publication_expires_at BIGINT,
        CHECK ((publication_ref IS NULL) = (publication_expires_at IS NULL))
    )""",
    "CREATE INDEX upload_expiry ON upload(expires_at)",
    "CREATE INDEX upload_account_space ON upload(account_ref,space_ref,upload_ref)",
    *CLEANUP_DDL,
)
SCHEMA_FINGERPRINT = ddl_fingerprint(POSTGRES_DDL)
_PUBLICATION_LEASE_SECONDS = 60

type QueueResult = tuple[Literal["analyzing", "accepted", "ready_to_accept"], str | None]


@dataclass(frozen=True, slots=True, repr=False)
class UploadPublicationLease:
    """本地复制的持久发布资格；最终重命名前必须再次核对原代次和截止。"""

    upload_ref: str
    publication_ref: str
    epoch: int
    expires_at: float
    manifest_bytes: bytes


@dataclass(frozen=True, slots=True)
class UploadHandoffState:
    """原收件的交接结果与空间规则发布回执。"""

    failed: bool
    pending_rule: bool
    publication_ref: str | None


@dataclass(frozen=True, slots=True)
class RuleUploadBatch:
    """已接收并分析的原上传操作，按首份或同批剩余文件交给知识控制面。"""

    publication_ref: str
    space_ref: str
    rule_ref: str
    operations: tuple[str, ...]


class _UploadListPage(TypedDict):
    """上传列表的内部结构化返回，避免调用方把固定字段退化为 object。"""

    items: list[dict[str, object]]
    next_after_ref: str | None


class UploadStore:
    """上传交接与本地副本清理账本；知识处理状态由控制服务提供。"""

    def __init__(
        self,
        root: Path,
        database: PostgresDatabase,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """绑定安装器提供的私有文件根、PostgreSQL 连接与时钟；初始化不执行 DDL 或文件写入。"""
        if not root.is_absolute() or has_redirect_path_component(root):
            raise ValueError("upload_root_invalid")
        self.root, self.database, self.clock = root, database, clock
        self.work_available = asyncio.Event()
        self._queue_after: tuple[bool, int, str] | None = None

    async def astart(self) -> None:
        """核对安装器登记的域结构与文件根，不接管共享池的生命周期。"""
        if not self.root.is_dir() or has_redirect_path_component(self.root):
            raise ValueError("upload_root_invalid")
        await self.require_schema()

    async def require_schema(self) -> None:
        """核对所绑定上传域的迁移登记、存储代次与实际结构。"""
        await self.database.validate_schema(
            domain="wb_upload", version=_STORAGE_VERSION, fingerprint=SCHEMA_FINGERPRINT
        )

    @asynccontextmanager
    async def _connection(
        self, *, maintenance: bool = False, read_only: bool = False
    ) -> AsyncIterator[PostgresTransaction]:
        """普通操作共享维护栅栏，清理独占栅栏；上传正文和宿主复制均在事务外执行。"""
        async with self.database.transaction(read_only=read_only) as connection:
            await connection.lock("wb_upload", "maintenance", shared=not maintenance)
            if not read_only:
                control = await connection.fetch_one(
                    "SELECT active_operation_ref FROM upload_maintenance WHERE singleton=1"
                )
                if control is None or control["active_operation_ref"] is not None:
                    raise UploadError("upload_maintenance_active")
            yield connection

    async def _row(self, connection: PostgresTransaction, upload_ref: str, account_ref: str) -> PostgresRow:
        """账户边界及数据库期限共同决定暂存对象能否继续使用。"""
        require_uuidv7_v1(upload_ref, field_name="upload_ref")
        row = await connection.fetch_one(
            "SELECT * FROM upload WHERE upload_ref=%s AND account_ref=%s", (upload_ref, account_ref)
        )
        if row is None:
            raise UploadError("upload_not_found")
        if row["state"] not in {"queued", "analyzing"} and row["expires_at"] <= timestamp_microseconds(self.clock()):
            raise UploadError("upload_expired")
        return row

    async def find_replay(self, request: UploadRequest, space_ref: str, account_ref: str) -> UploadView | None:
        """实时来源版本校验之前先核对原请求，不能用后续更新否定已固定的上传身份。"""
        async with self._connection(read_only=True) as connection:
            return await self._existing_request(connection, request, space_ref, account_ref)

    async def _existing_request(
        self,
        connection: PostgresTransaction,
        request: UploadRequest,
        space_ref: str,
        account_ref: str,
    ) -> UploadView | None:
        """读取同一操作的规范输入，身份、内容或空间不一致时拒绝替换。"""
        existing = await connection.fetch_one("SELECT * FROM upload WHERE operation_ref=%s", (request.operation_ref,))
        if existing is None:
            return None
        if (
            existing["request_bytes"] != canonical_json_bytes_v1(request.model_dump(mode="json"))
            or existing["space_ref"] != space_ref
            or existing["account_ref"] != account_ref
        ):
            raise UploadError("request_digest_conflict")
        return self._view(await self._row(connection, existing["upload_ref"], account_ref))

    async def create(
        self,
        request: UploadRequest,
        space_ref: str,
        account_ref: str,
        *,
        audience_kind: KnowledgeAudienceKind,
        rule_operation_ref: str | None = None,
    ) -> UploadView:
        """固定一次上传的全部身份；同一操作的不同资料信息不能覆盖原请求。"""
        raw = canonical_json_bytes_v1(request.model_dump(mode="json"))
        async with self._connection() as connection:
            await connection.lock("wb_upload", "quota")
            now = timestamp_microseconds(self.clock())
            existing = await self._existing_request(connection, request, space_ref, account_ref)
            if existing is not None:
                return existing
            if request.public_rights is not None and not timestamp_microseconds(
                request.public_rights.rights_valid_from.timestamp()
            ) <= now < timestamp_microseconds(request.public_rights.rights_expires_at.timestamp()):
                raise UploadError("upload_rights_not_current")
            usage = await connection.fetch_one(
                "SELECT COALESCE(sum(size_bytes),0) AS bytes, count(*) AS items FROM upload"
            )
            if usage is None:
                raise RuntimeError("上传容量计数缺失")
            if usage["bytes"] + request.size_bytes > _UPLOAD_QUOTA_BYTES or usage["items"] >= 1000:
                raise UploadError("upload_quota_exceeded")
            if shutil.disk_usage(self.root).free < request.size_bytes + _FREE_RESERVE_BYTES:
                raise UploadError("upload_storage_insufficient")
            upload_ref = new_reference()
            refs = {
                key: new_reference()
                for key in (
                    "source_version_ref",
                    "basis_ref",
                    "declaration_ref",
                    "source_lineage_ref",
                    "acl_policy_ref",
                    "source_object_ref",
                )
            }
            # 更新沿用原来源；暂存清理和导入清单必须消费同一组身份，不能各自生成来源引用。
            refs["source_ref"] = request.source_ref or new_reference()
            if rule_operation_ref is not None and request.supports_rule_receipt(audience_kind):
                # 从服务端的空间回读固定修订。已有收件回放始终保留最初的选择。
                require_uuidv7_v1(rule_operation_ref, field_name="rule_operation_ref")
                refs["pending_rule_ref"] = rule_operation_ref
            await require_scope_allows_row(
                connection,
                {
                    "space_ref": space_ref,
                    "object_refs": json.dumps(refs),
                    "confirmed_access_revision": request.expected_access_revision,
                },
            )
            # 先校验生成的导入清单，未通过时不登记暂存；真实摘要在接收后替换。
            upload_contracts.create_import_manifest(
                request,
                space_ref=space_ref,
                audience_kind=audience_kind,
                producer_ref=account_ref,
                package_ref=upload_ref,
                object_refs=refs,
                content_digest="sha256:" + "0" * 64,
                produced_at=datetime.fromtimestamp(microseconds_timestamp(now), UTC),
            )
            await connection.execute(
                "INSERT INTO upload(upload_ref,operation_ref,space_ref,account_ref,audience_kind,"
                "request_bytes,object_refs,size_bytes,"
                "created_at,expires_at,state,revision,confirmed_access_revision) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1,%s)",
                (
                    upload_ref,
                    request.operation_ref,
                    space_ref,
                    account_ref,
                    audience_kind.value,
                    raw,
                    json.dumps(refs),
                    request.size_bytes,
                    now,
                    now + _RETENTION_SECONDS * 1_000_000,
                    "awaiting_content",
                    request.expected_access_revision,
                ),
            )
            return self._view(await self._row(connection, upload_ref, account_ref))

    async def pending_rule_uploads(self) -> tuple[RuleUploadBatch, ...]:
        """按空间重放已冻结的集合，同批先交付指定首份，再合并已就绪的余件。"""
        async with self._connection() as connection:
            # 仅在收件库内冻结本轮提交集合。知识库调用在事务外，上传和文件处理不持有此锁。
            await connection.lock("wb_rule_offer", "selection")
            rows = await connection.fetch_all("""
                WITH pending AS MATERIALIZED (
                    SELECT upload_ref,operation_ref,space_ref,account_ref,created_at,expires_at,
                        object_refs::jsonb->>'pending_rule_ref' AS rule_ref,
                        object_refs::jsonb->>'rule_offer_ref' AS claimed_ref,
                        request->>'batch_ref' AS batch_ref,(request->>'batch_position')::int AS position,
                        (request->>'batch_size')::int AS batch_size
                    FROM upload CROSS JOIN LATERAL (SELECT convert_from(request_bytes,'UTF8')::jsonb AS request) doc
                    WHERE state='accepted' AND failure_code IS NULL
                        AND object_refs::jsonb ? 'pending_rule_ref'
                ), waiting_batches AS (
                    SELECT space_ref,account_ref,batch_ref FROM pending WHERE batch_ref IS NOT NULL
                    GROUP BY space_ref,account_ref,batch_ref
                    HAVING bool_or(position>0 AND claimed_ref IS NULL) AND NOT bool_or(position=0)
                ), receipts AS (
                    SELECT b.space_ref,b.account_ref,b.batch_ref,
                        count(DISTINCT (request->>'batch_position')::int) AS positions
                    FROM waiting_batches b JOIN upload u USING (space_ref,account_ref)
                    CROSS JOIN LATERAL (SELECT convert_from(u.request_bytes,'UTF8')::jsonb AS request) doc
                    WHERE request->>'batch_ref'=b.batch_ref AND (u.state='accepted' OR u.failure_code IS NOT NULL)
                    GROUP BY b.space_ref,b.account_ref,b.batch_ref
                ), batches AS (
                    SELECT p.space_ref,p.rule_ref,p.claimed_ref,
                        COALESCE(p.claimed_ref,(array_agg(p.upload_ref ORDER BY p.created_at,p.upload_ref))[1])
                            AS publication_ref,
                        array_agg(p.operation_ref ORDER BY p.operation_ref) AS operations,min(p.created_at) AS oldest
                    FROM pending p LEFT JOIN receipts r USING (space_ref,account_ref,batch_ref)
                    WHERE p.claimed_ref IS NOT NULL OR COALESCE(p.position,0)=0
                        OR (r.positions IS NOT NULL AND (r.positions=p.batch_size OR p.expires_at<=%s))
                    GROUP BY p.space_ref,p.account_ref,p.rule_ref,p.claimed_ref,
                        CASE WHEN p.claimed_ref IS NULL AND COALESCE(p.position,0)=0 THEN p.upload_ref END,
                        CASE WHEN p.claimed_ref IS NULL AND p.position>0 THEN p.batch_ref END
                ) SELECT DISTINCT ON (space_ref) space_ref,rule_ref,publication_ref,operations,claimed_ref FROM batches
                  ORDER BY space_ref,(claimed_ref IS NULL),oldest,publication_ref
            """, (timestamp_microseconds(self.clock()),))
            for row in rows:
                if row["claimed_ref"] is None:
                    await connection.execute("""
                        UPDATE upload SET object_refs=(object_refs::jsonb ||
                            jsonb_build_object('rule_offer_ref',%s::text))::text
                        WHERE space_ref=%s AND operation_ref=ANY(%s::text[])
                            AND object_refs::jsonb->>'pending_rule_ref'=%s
                    """, (row["publication_ref"], row["space_ref"], row["operations"], row["rule_ref"]))
        return tuple(RuleUploadBatch(row["publication_ref"], row["space_ref"], row["rule_ref"],
                                     tuple(row["operations"])) for row in rows)

    async def finish_rule_offer(self, batch: RuleUploadBatch, *, accepted: tuple[str, ...]) -> None:
        """保留原规则引用；重复回执只能结清同空间、同修订的原上传。"""
        async with self._connection() as connection:
            await connection.execute("""
                UPDATE upload SET object_refs=((object_refs::jsonb-'pending_rule_ref'-'rule_offer_ref') ||
                    jsonb_strip_nulls(jsonb_build_object('offered_rule_ref',%s::text,'rule_publication_ref',
                        CASE WHEN operation_ref=ANY(%s::text[]) THEN %s::text END)))::text
                WHERE space_ref=%s AND operation_ref=ANY(%s::text[]) AND object_refs::jsonb->>'rule_offer_ref'=%s
                    AND object_refs::jsonb->>'pending_rule_ref'=%s
            """, (batch.rule_ref, list(accepted), batch.publication_ref,
                  batch.space_ref, list(batch.operations), batch.publication_ref, batch.rule_ref))

    async def bind_received_uploads(
        self, account_ref: str, operation_refs: tuple[str, ...],
    ) -> UploadQuestionSources | None:
        """以原账户一次读取已收齐字节的操作，不从浏览器或目录当前版推断版本。"""
        async with self._connection(read_only=True) as connection:
            rows = await connection.fetch_all(
                "SELECT operation_ref,space_ref,object_refs,"
                "convert_from(request_bytes,'UTF8')::jsonb->>'filename' AS filename,"
                "convert_from(request_bytes,'UTF8')::jsonb->>'batch_ref' AS batch_ref FROM upload "
                "WHERE account_ref=%s AND operation_ref=ANY(%s::text[]) AND content_digest IS NOT NULL "
                "AND manifest_bytes IS NOT NULL AND state NOT IN ('awaiting_content','receiving') "
                "AND (expires_at>%s OR state IN ('queued','analyzing')) "
                "ORDER BY operation_ref",
                (account_ref, list(operation_refs), timestamp_microseconds(self.clock())),
            )
        if not rows or len(rows) != len(operation_refs):
            return None
        space, batch = rows[0]["space_ref"], rows[0]["batch_ref"]
        if any(row["space_ref"] != space or row["batch_ref"] != batch for row in rows) or (len(rows) > 1 and not batch):
            return None
        versions = []
        for row in rows:
            refs = json.loads(row["object_refs"])
            versions.append(UploadedVersion(operation_ref=row["operation_ref"], source_ref=refs["source_ref"],
                                            source_version_ref=refs["source_version_ref"], filename=row["filename"]))
        return UploadQuestionSources(space_ref=space, versions=tuple(versions))

    async def handoff_outcomes(
        self, account_ref: str, selection: UploadQuestionSources,
    ) -> dict[str, UploadHandoffState]:
        """读取原上传的交接和规则回执，发布进度仍由知识控制面提供。"""
        async with self._connection(read_only=True) as connection:
            rows = await connection.fetch_all(
                "SELECT operation_ref,state,failure_code,"
                "object_refs::jsonb ? 'pending_rule_ref' AS pending_rule,"
                "object_refs::jsonb->>'rule_publication_ref' AS publication_ref "
                "FROM upload WHERE account_ref=%s AND space_ref=%s "
                "AND operation_ref=ANY(%s::text[]) AND (expires_at>%s OR state IN ('queued','analyzing'))",
                (account_ref, selection.space_ref, [item.operation_ref for item in selection.versions],
                 timestamp_microseconds(self.clock())),
            )
        return {row["operation_ref"]: UploadHandoffState(
            bool(row["failure_code"] and row["state"] in {"accepted", "ready_to_accept"}),
            row["pending_rule"], row["publication_ref"],
        ) for row in rows}

    async def read(self, upload_ref: str, account_ref: str) -> UploadView:
        """重连后读取同一操作关联，不凭客户端记忆判断是否重新受理。"""
        async with self._connection(read_only=True) as connection:
            return self._view(await self._row(connection, upload_ref, account_ref))

    async def read_details(self, upload_ref: str, account_ref: str) -> UploadDetails:
        """详情按当前账户读取原上传请求，列表仍只返回必要的摘要字段。"""
        async with self._connection(read_only=True) as connection:
            row = await self._row(connection, upload_ref, account_ref)
            request = upload_contracts.read_registered_upload_request(row)
            return UploadDetails(**self._view(row, request=request).model_dump(), request=request)

    async def list_page(
        self,
        account_ref: str,
        after_ref: str | None = None,
        space_ref: str | None = None,
        operation_ref: str | None = None,
    ) -> _UploadListPage:
        """按账户和空间分页；丢失创建回执时用原操作唯一索引精确恢复。"""
        if after_ref is not None:
            require_uuidv7_v1(after_ref, field_name="after_ref")
        if space_ref is not None:
            require_uuidv7_v1(space_ref, field_name="space_ref")
        if operation_ref is not None:
            require_uuidv7_v1(operation_ref, field_name="operation_ref")
        operation_filter = " AND operation_ref=%s" if operation_ref is not None else ""
        parameters = (account_ref, timestamp_microseconds(self.clock()), after_ref, after_ref, space_ref, space_ref)
        async with self._connection(read_only=True) as connection:
            rows = await connection.fetch_all(
                "SELECT * FROM upload WHERE account_ref=%s AND (expires_at>%s OR state IN ('queued','analyzing')) "
                "AND (%s::text IS NULL OR upload_ref<%s) "
                "AND (%s::text IS NULL OR space_ref=%s) " + operation_filter + " ORDER BY upload_ref DESC LIMIT 51",
                (*parameters, operation_ref) if operation_ref is not None else parameters,
            )
        return {
            "items": [self._view(row).model_dump(mode="json") for row in rows[:50]],
            "next_after_ref": rows[49]["upload_ref"] if len(rows) > 50 else None,
        }

    async def begin_receive(self, upload_ref: str, account_ref: str) -> tuple[UploadRequest, str, Path]:
        """用接收标识排除同文件并发写入，不占用资料处理器的并发名额。"""
        async with self._connection() as connection:
            await connection.lock("wb_upload", "receivers")
            await connection.lock("wb_upload_publication", upload_ref)
            await self._release_stale_receivers(connection, timestamp_microseconds(self.clock()))
            row = await self._row(connection, upload_ref, account_ref)
            if row["state"] != "awaiting_content":
                raise UploadError("upload_content_already_received_or_receiving")
            request = UploadRequest.model_validate_json(row["request_bytes"])
            receiving = await connection.fetch_one("SELECT count(*) AS total FROM upload WHERE state='receiving'")
            if receiving is None:
                raise RuntimeError("上传接收计数缺失")
            if receiving["total"] >= 4:
                raise UploadError("upload_receivers_busy")
            receiver = new_reference()
            directory = self.root / upload_ref
            await complete_blocking(directory.mkdir, exist_ok=True, mode=0o700)
            await connection.execute(
                "UPDATE upload SET state='receiving',revision=revision+1,receiver_ref=%s,receiver_expires_at=%s,"
                "failure_code=NULL WHERE upload_ref=%s",
                (receiver, timestamp_microseconds(self.clock()) + 600_000_000, upload_ref),
            )
        return request, receiver, directory / receiver

    async def finish_receive(self, upload_ref: str, account_ref: str, receiver: str, digest: str) -> UploadView:
        """接收完成后保存唯一清单；到期或接收身份变化时不能发布内容。"""
        async with self._connection() as connection:
            await connection.lock("wb_upload_publication", upload_ref)
            row = await self._row(connection, upload_ref, account_ref)
            self._require_receiving_lease(row, receiver)
            request = UploadRequest.model_validate_json(row["request_bytes"])
            package = upload_contracts.create_import_manifest(
                request,
                space_ref=row["space_ref"],
                audience_kind=KnowledgeAudienceKind(row["audience_kind"]),
                producer_ref=account_ref,
                package_ref=upload_ref,
                object_refs=json.loads(row["object_refs"]),
                content_digest=digest,
                produced_at=datetime.fromtimestamp(microseconds_timestamp(row["created_at"]), UTC),
            )
            # 清单准备同样消耗原租约，文件发布和数据库采用各自核对当时的截止。
            self._require_receiving_lease(row, receiver)
            await complete_blocking(self._publish_received_files, upload_ref, receiver, package)
            self._require_receiving_lease(row, receiver)
            await connection.execute(
                "UPDATE upload SET state='ready_to_accept',revision=revision+1,content_digest=%s,manifest_bytes=%s,"
                "receiver_ref=NULL,receiver_expires_at=NULL WHERE upload_ref=%s",
                (digest, package.manifest_canonical_bytes, upload_ref),
            )
            return self._view(await self._row(connection, upload_ref, account_ref))

    def _publish_received_files(
        self,
        upload_ref: str,
        receiver: str,
        package: ImmutableImportPackageV1,
    ) -> None:
        """重命名已收正文、以 0600 写入清单并同步目录，不在事务内复制正文。"""
        directory = self.root / upload_ref
        os.replace(directory / receiver, directory / package.objects[0].relative_path)
        with open(directory / "manifest.json", "wb", opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
            if os.name == "posix":
                os.fchmod(stream.fileno(), 0o600)
            stream.write(package.manifest_canonical_bytes)
            stream.flush()
            os.fsync(stream.fileno())
        durability.fsync_directory(directory)

    def _require_receiving_lease(self, row: PostgresRow, receiver: str) -> None:
        """写事务内复用同一领取快照，每次外部发布或采用前核对当前时间，不延长原截止。"""
        now = timestamp_microseconds(self.clock())
        if row["expires_at"] <= now:
            raise UploadError("upload_expired")
        if (
            row["state"] != "receiving"
            or row["receiver_ref"] != receiver
            or row["receiver_expires_at"] is None
            or row["receiver_expires_at"] <= now
        ):
            raise UploadError("upload_receiver_conflict")

    async def fail_receive(self, upload_ref: str, receiver: str, reason: str) -> None:
        """清理成功后才释放当前领取；迟到失败只回收旧叶子，不改写后继或已采用目录。"""
        require_uuidv7_v1(upload_ref, field_name="upload_ref")
        require_uuidv7_v1(receiver, field_name="receiver_ref")
        async with self._connection() as connection:
            await connection.lock("wb_upload_publication", upload_ref)
            row = await connection.fetch_one(
                "SELECT state,receiver_ref FROM upload WHERE upload_ref=%s",
                (upload_ref,),
            )
            if row is None:
                return
            if row["state"] == "receiving" and row["receiver_ref"] == receiver:
                await complete_blocking(upload_files.discard_upload_directory, self.root, upload_ref)
                await connection.execute(
                    "UPDATE upload SET state='awaiting_content',revision=revision+1,receiver_ref=NULL,"
                    "receiver_expires_at=NULL,failure_code=%s WHERE upload_ref=%s",
                    (reason, upload_ref),
                )
            else:
                path = self.root / upload_ref / receiver
                if has_redirect_path_component(path):
                    raise UploadError("upload_cleanup_path_changed")
                await complete_blocking(path.unlink, missing_ok=True)

    async def import_request(self, upload_ref: str, account_ref: str) -> tuple[UploadRequest, ImmutableImportPackageV1]:
        """只对已完整接收的原规范字节交接；受理后的请求重传仍返回相同包。"""
        async with self._connection(read_only=True) as connection:
            row = await self._row(connection, upload_ref, account_ref)
            if row["state"] not in {"ready_to_accept", "accepted"}:
                raise UploadError("upload_content_required")
            request, package = upload_contracts.read_upload_import(row)
            return request.model_copy(update={"expected_access_revision": row["confirmed_access_revision"]}), package

    async def begin_publication(self, upload_ref: str, account_ref: str) -> UploadPublicationLease:
        """在短事务领取有界复制资格；大型复制不占用连接或数据库锁。"""
        async with self._connection() as connection:
            await connection.lock("wb_upload_publication", upload_ref)
            row = await self._row(connection, upload_ref, account_ref)
            if row["state"] not in {"ready_to_accept", "accepted"} or row["manifest_bytes"] is None:
                raise UploadError("upload_content_required")
            upload_contracts.read_upload_manifest(row)
            now = timestamp_microseconds(self.clock())
            if row["publication_expires_at"] is not None and row["publication_expires_at"] > now:
                raise UploadError("upload_publication_busy")
            reference = new_reference()
            epoch = row["publication_epoch"] + 1
            expires = min(row["expires_at"], now + _PUBLICATION_LEASE_SECONDS * 1_000_000)
            await connection.execute(
                "UPDATE upload SET publication_ref=%s,publication_epoch=%s,publication_expires_at=%s "
                "WHERE upload_ref=%s",
                (reference, epoch, expires, upload_ref),
            )
            return UploadPublicationLease(
                upload_ref, reference, epoch, microseconds_timestamp(expires), bytes(row["manifest_bytes"])
            )

    async def release_publication(self, lease: UploadPublicationLease) -> None:
        """只释放原领取，不清除后来接手的发布资格；复制失败也保留上传正文供重试。"""
        async with self._connection() as connection:
            await connection.lock("wb_upload_publication", lease.upload_ref)
            await connection.execute(
                "UPDATE upload SET publication_ref=NULL,publication_expires_at=NULL "
                "WHERE upload_ref=%s AND publication_ref=%s AND publication_epoch=%s",
                (lease.upload_ref, lease.publication_ref, lease.epoch),
            )

    async def read_publication(self, upload_ref: str) -> UploadPublicationLease:
        """只读 helper 读取运行身份已经领取的资格；不代替运行身份申请或延长租约。"""
        require_uuidv7_v1(upload_ref, field_name="upload_ref")
        async with self._connection(read_only=True) as connection:
            row = await connection.fetch_one("SELECT * FROM upload WHERE upload_ref=%s", (upload_ref,))
            if row is None or row["publication_ref"] is None or row["manifest_bytes"] is None:
                raise UploadError("upload_publication_unavailable")
            upload_contracts.read_upload_manifest(row)
            lease = UploadPublicationLease(
                upload_ref,
                row["publication_ref"],
                row["publication_epoch"],
                microseconds_timestamp(row["publication_expires_at"]),
                bytes(row["manifest_bytes"]),
            )
            self._require_publication(row, lease)
            return lease

    @asynccontextmanager
    async def finalize_publication(self, lease: UploadPublicationLease) -> AsyncIterator[None]:
        """只在最终原子重命名和目录同步窗口持锁；调用方必须提前完成全部正文复制。"""
        async with self._connection() as connection:
            await connection.lock("wb_upload_publication", lease.upload_ref)
            row = await connection.fetch_one("SELECT * FROM upload WHERE upload_ref=%s", (lease.upload_ref,))
            self._require_publication(row, lease)
            yield

    def _require_publication(self, row: PostgresRow | None, lease: UploadPublicationLease) -> None:
        """旧租约、旧代次、变化的清单和到期后的迟到复制都不能进入最终发布窗口。"""
        now = timestamp_microseconds(self.clock())
        if (
            row is None
            or row["state"] not in {"ready_to_accept", "accepted"}
            or row["publication_ref"] != lease.publication_ref
            or row["publication_epoch"] != lease.epoch
            or row["publication_expires_at"] != timestamp_microseconds(lease.expires_at)
            or row["publication_expires_at"] <= now
            or row["expires_at"] <= now
            or row["manifest_bytes"] != lease.manifest_bytes
        ):
            raise UploadError("upload_publication_conflict")

    async def confirm_access_revision(
        self, upload_ref: str, account_ref: str, *, expected_upload_revision: int, access_revision: str
    ) -> UploadView:
        """仅对控制面已证明未受理的上传重新确认空间修订，保留原文件、清单及操作引用。

        原始资料信息不改写；并发旧提交仍由知识事务的修订检查拒绝。
        """
        async with self._connection() as connection:
            await connection.lock("wb_upload_publication", upload_ref)
            row = await self._row(connection, upload_ref, account_ref)
            if row["state"] != "ready_to_accept":
                raise UploadError("upload_reconfirmation_disallowed")
            if row["confirmed_access_revision"] == access_revision:
                return self._view(row)
            if row["revision"] != expected_upload_revision:
                raise UploadError("upload_revision_conflict")
            await connection.execute(
                "UPDATE upload SET confirmed_access_revision=%s,revision=revision+1 WHERE upload_ref=%s",
                (access_revision, upload_ref),
            )
            return self._view(await self._row(connection, upload_ref, account_ref))

    async def enqueue(self, upload_ref: str, account_ref: str, access_revision: str) -> UploadView:
        """只有完成准备并登记原身份的文件能进入持久队列；重复提交沿用原行。"""
        async with self._connection() as connection:
            await connection.lock("wb_upload_publication", upload_ref)
            row = await self._row(connection, upload_ref, account_ref)
            if row["confirmed_access_revision"] != access_revision:
                raise UploadError("upload_revision_conflict")
            if row["state"] == "ready_to_accept":
                await connection.execute(
                    "UPDATE upload SET state='queued',revision=revision+1,failure_code=NULL WHERE upload_ref=%s",
                    (upload_ref,),
                )
            elif row["state"] not in {"queued", "analyzing", "accepted"}:
                raise UploadError("upload_content_required")
            view = self._view(await self._row(connection, upload_ref, account_ref))
        if row["state"] == "ready_to_accept":
            self.work_available.set()
        return view

    async def advance_queue(
        self, advance: Callable[[UploadView, str, tuple[str, ...]], Awaitable[QueueResult | None]],
    ) -> None:
        """对账本轮在途收件并受理独立上传；每项单独提交，慢文件不挡住同批已完成文件。"""
        after = self._queue_after
        order = "(state='queued'),created_at,upload_ref"
        # 满页后轮转可处理项。受阻项排在页尾，仅当前序操作在本轮释放名额时再次核对。
        rotation = f"(({order}) <= (%s,%s,%s)), " if after else ""
        async with self._connection(read_only=True) as connection:
            candidates = await connection.fetch_all(
                _ANALYZING_UPLOADS + "SELECT u.upload_ref,u.created_at,u.state, (u.state='queued' AND "
                + _UPLOAD_BLOCKED + ") AS blocked "
                "FROM upload u WHERE u.state IN ('queued','analyzing') ORDER BY blocked, " + rotation + order +
                " LIMIT %s", (*(after or ()), _QUEUE_PAGE_SIZE),
            )
        full_page = len(candidates) == _QUEUE_PAGE_SIZE
        if not full_page:
            self._queue_after = None
        released = False
        for index, candidate in enumerate(candidates):
            if candidate["blocked"] and not released:
                break
            if full_page:
                self._queue_after = candidate["state"] == "queued", candidate["created_at"], candidate["upload_ref"]
            first_ready = False
            async with self._connection() as connection:
                queued = candidate["state"] == "queued"
                if queued:
                    await connection.lock("wb_upload", "import_queue")
                row = await connection.fetch_one(
                    (_ANALYZING_UPLOADS if queued else "") +
                    "SELECT u.* FROM upload u WHERE u.upload_ref=%s AND u.state=%s "
                    + ("AND NOT " + _UPLOAD_BLOCKED if queued else "") + " FOR UPDATE OF u",
                    (candidate["upload_ref"], candidate["state"]),
                )
                if row is not None:
                    state = await self._advance_upload(connection, row, advance)
                    released = released or (not queued and state != "analyzing")
                    if state != row["state"] and state in {"analyzing", "accepted"} and index + 1 < len(candidates):
                        first_ready = json.loads(row["request_bytes"]).get("batch_position") == 0
            if first_ready:
                # 首份受理或处理完成后立即交给本轮发布与宿主调度。其余收件由下一轮接着核对。
                self.work_available.set()
                return

    async def _advance_upload(
        self, connection: PostgresTransaction, row: PostgresRow,
        advance: Callable[[UploadView, str, tuple[str, ...]], Awaitable[QueueResult | None]],
    ) -> str:
        """按原操作重验权限并保存交接结果，公共批次沿用同批修订证明。"""
        request, package = upload_contracts.read_upload_import(row)
        view = self._view(row, request=request)
        siblings: tuple[str, ...] = ()
        if row["audience_kind"] == "platform_public" and row["state"] == "queued" and request.batch_ref is not None:
            peers = await connection.fetch_all(
                "SELECT operation_ref FROM upload WHERE account_ref=%s AND space_ref=%s "
                "AND state='accepted' AND convert_from(request_bytes,'UTF8')::jsonb->>'batch_ref'=%s",
                (row["account_ref"], view.space_ref, request.batch_ref),
            )
            siblings = tuple(peer["operation_ref"] for peer in peers)
        result = await advance(view, package.manifest_digest, siblings)
        if result is None:
            return str(row["state"])
        state, reason = result
        if state != row["state"] or reason != row["failure_code"]:
            await connection.execute(
                "UPDATE upload SET state=%s,failure_code=%s,revision=revision+1,"
                "expires_at=greatest(expires_at,%s) WHERE upload_ref=%s",
                (state, reason, timestamp_microseconds(self.clock() + _RETENTION_SECONDS), view.upload_ref),
            )
        return state

    async def mark_accepted(self, upload_ref: str, account_ref: str) -> UploadView:
        """仅在控制服务受理返回后标注交接完成；不把它解释为解析成功。"""
        async with self._connection() as connection:
            await connection.lock("wb_upload_publication", upload_ref)
            await self._row(connection, upload_ref, account_ref)
            await connection.execute(
                "UPDATE upload SET state='accepted',revision=revision+1 WHERE upload_ref=%s "
                "AND state='ready_to_accept'",
                (upload_ref,),
            )
            return self._view(await self._row(connection, upload_ref, account_ref))

    @staticmethod
    def _view(row: PostgresRow, *, request: UploadRequest | None = None) -> UploadView:
        """不向暂存列表返回权利证明信息、文件路径或资料正文。"""
        if request is None:
            request = UploadRequest.model_validate_json(row["request_bytes"])
        return UploadView(
            upload_ref=row["upload_ref"],
            operation_ref=row["operation_ref"],
            space_ref=row["space_ref"],
            filename=request.filename,
            size_bytes=request.size_bytes,
            state="accepted" if row["state"] == "analyzing" else row["state"],
            content_digest=row["content_digest"],
            created_at=utc_text(datetime.fromtimestamp(microseconds_timestamp(row["created_at"]), UTC)),
            expires_at=utc_text(datetime.fromtimestamp(microseconds_timestamp(row["expires_at"]), UTC)),
            revision=row["revision"],
            expected_access_revision=row["confirmed_access_revision"],
            failure_code=row["failure_code"],
        )

    async def maintain(self, *, current_time: datetime | None = None) -> int:
        """按登记截止与在途状态回收暂存，保留待结算规则回执并释放中断接收名额。"""
        now = timestamp_microseconds(self.clock() if current_time is None else current_time.timestamp())
        async with self._connection(maintenance=True) as connection:
            await self._release_stale_receivers(connection, now)
            expired = await connection.fetch_all(
                "SELECT upload_ref,state,object_refs,request_bytes,audience_kind "
                "FROM upload WHERE expires_at<=%s AND (manifest_bytes IS NOT NULL OR state<>'accepted' "
                "OR NOT object_refs::jsonb ? 'pending_rule_ref') "
                "AND state NOT IN ('receiving','queued','analyzing') "
                "AND (publication_expires_at IS NULL OR publication_expires_at<=%s) "
                "AND NOT (audience_kind='platform_public' AND state='accepted' AND EXISTS ("
                "SELECT 1 FROM upload pending WHERE pending.account_ref=upload.account_ref "
                "AND pending.space_ref=upload.space_ref AND pending.state IN ('queued','analyzing','ready_to_accept') "
                "AND convert_from(pending.request_bytes,'UTF8')::jsonb->>'batch_ref'="
                "convert_from(upload.request_bytes,'UTF8')::jsonb->>'batch_ref')) "
                "LIMIT %s FOR UPDATE OF upload SKIP LOCKED",
                (now, now, _EXPIRY_PAGE_SIZE),
            )
            for row in expired:
                receipt = upload_contracts.upload_rule_receipt(
                    row["state"], json.loads(row["object_refs"]),
                    request=UploadRequest.model_validate_json(row["request_bytes"]),
                    audience_kind=KnowledgeAudienceKind(row["audience_kind"]),
                )
                await complete_blocking(upload_files.discard_upload_directory, self.root, row["upload_ref"])
                if receipt == "pending":
                    # 暂存正文按时清理；后台核对规则只需持久收件引用，规则结算后再回收该行。
                    await connection.execute("UPDATE upload SET manifest_bytes=NULL WHERE upload_ref=%s",
                                             (row["upload_ref"],))
                else:
                    await connection.execute("DELETE FROM upload WHERE upload_ref=%s", (row["upload_ref"],))
            return len(expired)

    async def _release_stale_receivers(self, connection: PostgresTransaction, now: int) -> None:
        """接收预算锁内按原领取重新核对过期状态，避免清理等待期间覆盖已完成的发布。"""
        stale = await connection.fetch_all(
            "SELECT upload_ref FROM upload WHERE state='receiving' AND receiver_expires_at<=%s ORDER BY upload_ref",
            (now,),
        )
        for candidate in stale:
            reference = candidate["upload_ref"]
            await connection.lock("wb_upload_publication", reference)
            row = await connection.fetch_one(
                "SELECT * FROM upload WHERE upload_ref=%s AND state='receiving' AND receiver_expires_at<=%s",
                (reference, now),
            )
            if row is None:
                continue
            await complete_blocking(upload_files.discard_upload_directory, self.root, reference)
            await connection.execute(
                "UPDATE upload SET state='awaiting_content',receiver_ref=NULL,receiver_expires_at=NULL,"
                "revision=revision+1,failure_code='upload_interrupted' WHERE upload_ref=%s",
                (reference,),
            )

    async def purge_expired(self, *, current_time: datetime) -> SystemArtifactPurgeReport:
        """由应用存储维护传入统一时点，清理过期上传暂存并报告是否仍有到期产物。"""
        count = await self.maintain(current_time=current_time)
        async with self._connection(read_only=True) as connection:
            overdue = (
                await connection.fetch_one(
                    "SELECT 1 FROM upload WHERE expires_at<=%s AND state NOT IN ('queued','analyzing') "
                    "AND (manifest_bytes IS NOT NULL OR state<>'accepted' "
                    "OR NOT object_refs::jsonb ? 'pending_rule_ref') "
                    "LIMIT 1",
                    (timestamp_microseconds(current_time.timestamp()),),
                )
            ) is not None
        return SystemArtifactPurgeReport(purged_count=count, overdue_remaining=overdue)


async def receive_content(
    store: UploadStore, upload_ref: str, account_ref: str, body: AsyncIterator[bytes]
) -> UploadView:
    """以 0600 流式保存并校验正文；记录已完成的领取，取消或失败后仍按原身份收尾。"""
    acquired_receiver: str | None = None

    async def acquire() -> tuple[UploadRequest, str, Path]:
        """领取任务结束前保存清理身份，避免等待者取消后丢失已经提交的领取。"""
        nonlocal acquired_receiver
        claim = await store.begin_receive(upload_ref, account_ref)
        acquired_receiver = claim[1]
        return claim

    try:
        request, receiver, path = await await_owned_task(create_boundary_task(acquire()))
        expected_header = request.media_type.header_prefix
        digest = hashlib.sha256()
        size = 0
        prefix = bytearray()
        with open(path, "xb", opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
            if os.name == "posix":
                os.fchmod(stream.fileno(), 0o600)
            async with asyncio.timeout(300):
                async for chunk in body:
                    size += len(chunk)
                    if size > request.size_bytes:
                        raise UploadError("upload_size_mismatch", size_limit_exceeded=True)
                    prefix.extend(chunk[: len(expected_header) - len(prefix)])
                    for offset in range(0, len(chunk), _CHUNK_BYTES):
                        part = chunk[offset : offset + _CHUNK_BYTES]
                        digest.update(part)
                        await complete_blocking(stream.write, part)
                await complete_blocking(stream.flush)
                await complete_blocking(os.fsync, stream.fileno())
        if size != request.size_bytes:
            raise UploadError("upload_size_mismatch")
        if prefix != expected_header:
            raise UploadError("upload_format_mismatch")
        return await store.finish_receive(upload_ref, account_ref, receiver, "sha256:" + digest.hexdigest())
    except BaseException as error:
        if acquired_receiver is not None:
            reason = error.reason if isinstance(error, UploadError) else "upload_interrupted"
            receiver = acquired_receiver

            async def cleanup() -> None:
                """在真实动作边界记录清理失败，不依赖异步等待最终交付的是异常还是取消。"""
                try:
                    await store.fail_receive(upload_ref, receiver, reason)
                except Exception as cleanup_error:
                    logging.getLogger(__name__).warning(
                        "workbench_upload_cleanup_failed upload_ref=%s receiver_ref=%s failure_type=%s",
                        upload_ref,
                        receiver,
                        type(cleanup_error).__name__,
                    )
                    raise

            try:
                await await_owned_task(create_boundary_task(cleanup()))
            except asyncio.CancelledError:
                # 清理已经结束；原取消、退出或中断优先于清理期间的新取消。
                if preserve_boundary_control_flow(error) is None:
                    raise
            except Exception:
                # 真实清理动作已经独立记录失败；外层继续传播原始异常。
                pass
        raise


async def maintain_uploads_v1(
    root: Path,
    database: PostgresDatabase,
    binding: ApplicationKnowledgeDeletionBindingV1,
    *,
    owner: tuple[int, int],
    maintenance_lock: Path,
    material_source_version_ref: str | None = None,
    observation_only: bool,
    maintain_copies: Callable[[frozenset[str]], None] | None = None,
    after_logical: Callable[[UploadLogicalCleanupInventory], Awaitable[None]] | None = None,
) -> UploadLogicalCleanupInventory:
    """短事务栅栏保护原范围清理；文件动作与宿主物理证明均在事务外完成。"""
    store = UploadStore(root, database)
    await store.astart()
    return await perform_cleanup(
        root,
        database,
        binding,
        clock=store.clock,
        owner=owner,
        maintenance_lock=maintenance_lock,
        material_source_version_ref=material_source_version_ref,
        observation_only=observation_only,
        maintain_copies=maintain_copies,
        after_logical=after_logical,
    )


def initialize_missing_upload_store(root: Path) -> bool:
    """创建缺失的受控上传文件根；数据库结构由统一迁移器安装。"""
    parent = root.parent
    info = parent.lstat()
    if (
        has_redirect_path_component(parent)
        or not stat.S_ISDIR(info.st_mode)
        or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (os.geteuid(), os.getegid(), 0o700)
    ):
        raise ValueError("upload_installation_data_root_invalid")
    try:
        root.mkdir(mode=0o700)
    except FileExistsError:
        return False
    owner = (os.geteuid(), os.getegid())
    owned_upload_path(root, owner, directory=True)
    for directory in (root, parent):
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    return True
