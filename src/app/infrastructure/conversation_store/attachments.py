"""私有附件按会话归属存储。原件分块随附件和会话级联清理，任务引用在受理事务内认领。"""

from collections.abc import AsyncIterable, AsyncIterator
from hashlib import sha256

from agent_contracts.knowledge.primitives import new_uuidv7_v1
from agent_contracts.tasks.sources import AttachmentSourceBinding
from app.application.conversation.errors import ConversationServiceError
from app.application.tasks.models import TaskOwner
from app.infrastructure.attachment_claims import VISIBLE_ATTACHMENTS, attachment_owner_key
from app.infrastructure.postgres import PostgresDatabase, PostgresRow, PostgresTransaction
from app.schemas.attachments import ATTACHMENT_CHUNK_BYTES, AttachmentCreate, AttachmentData
from app.schemas.response import ErrorCode

_FIELDS = ",".join("a." + field for field in AttachmentData.model_fields)


def _data(row: PostgresRow | None) -> AttachmentData:
    if row is None:
        raise ConversationServiceError(ErrorCode.CONVERSATION_NOT_FOUND)
    return AttachmentData.model_validate({field: row[field] for field in AttachmentData.model_fields})


async def validate_attachment_records(tx: PostgresTransaction) -> None:
    """按原上传声明验证附件状态，逐块核对已采用原件的顺序、完整长度和摘要。"""
    orphan = await tx.fetch_one(
        "SELECT 1 FROM conversation_attachment_chunks c LEFT JOIN conversation_attachments a "
        "USING(attachment_ref) WHERE a.attachment_ref IS NULL LIMIT 1"
    )
    if orphan is not None:
        raise ValueError("attachment_chunk_parent_missing")
    for row in await tx.fetch_all("SELECT * FROM conversation_attachments ORDER BY attachment_ref"):
        file = _data(row)
        declaration = AttachmentCreate.model_validate({
            field: row["expected_sha256" if field == "sha256" else field] for field in AttachmentCreate.model_fields
        }, strict=True)
        TaskOwner(source=row["owner_source"], namespace=row["authorization_space_ref"],
                  principal_id=row["principal_id"])
        if (file.state == "attached") != (file.expires_at is None):
            raise ValueError(f"attachment_expiry_state_invalid:{file.attachment_ref}")
        if (file.state == "pending" or declaration.sha256 is not None) and file.sha256 != declaration.sha256:
            raise ValueError(f"attachment_declared_digest_mismatch:{file.attachment_ref}")
        part, size, digest = 0, 0, sha256()
        while chunk := await tx.fetch_one(
            "SELECT part,CASE WHEN octet_length(content) BETWEEN 1 AND %s THEN content END AS content "
            "FROM conversation_attachment_chunks WHERE attachment_ref=%s AND part>=%s ORDER BY part LIMIT 1",
            (ATTACHMENT_CHUNK_BYTES, file.attachment_ref, part),
        ):
            content = chunk["content"]
            if (file.state == "pending" or type(chunk["part"]) is not int or chunk["part"] != part
                    or not isinstance(content, bytes) or not content):
                raise ValueError(f"attachment_chunks_invalid:{file.attachment_ref}:part={part}")
            size += len(content)
            if size > file.size_bytes:
                raise ValueError(f"attachment_size_mismatch:{file.attachment_ref}:part={part}")
            digest.update(content)
            part += 1
        if file.state != "pending" and (size != file.size_bytes or digest.hexdigest() != file.sha256):
            raise ValueError(f"attachment_content_mismatch:{file.attachment_ref}:parts={part}")


class PostgresAttachmentStore:
    """按会话、授权分区和成员保存附件元数据与分块原件。"""

    def __init__(self, database: PostgresDatabase) -> None:
        self._database = database

    async def authorize(self, owner: TaskOwner, binding: AttachmentSourceBinding) -> bool:
        """核对来源绑定的有效会话归属、原件摘要和已采用状态。"""
        async with self._database.transaction(read_only=True) as tx:
            return (
                await tx.fetch_one(
                    "SELECT 1" + VISIBLE_ATTACHMENTS + "AND a.attachment_ref=%s AND a.sha256=%s AND a.state='attached'",
                    (*attachment_owner_key(owner, binding.conversation_id),
                     binding.attachment_ref, binding.content_digest),
                )
                is not None
            )

    async def register(self, owner: TaskOwner, conversation_id: str, payload: AttachmentCreate) -> AttachmentData:
        """按有效会话与请求键登记有期限的待上传原件，拒绝不一致的重复声明。"""
        key = attachment_owner_key(owner, conversation_id)
        async with self._database.transaction() as tx:
            active = await tx.fetch_one(
                "SELECT 1 FROM conversations WHERE authorization_space_ref=%s "
                "AND conversation_id=%s AND deleted_at IS NULL FOR SHARE",
                key[:2],
            )
            if active is None:
                raise ConversationServiceError(ErrorCode.CONVERSATION_NOT_FOUND)
            row = await tx.fetch_one(
                "INSERT INTO conversation_attachments(attachment_ref,authorization_space_ref,"
                "conversation_id,owner_source,"
                "principal_id,request_key,filename,media_type,size_bytes,expected_sha256,sha256,state,expires_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'pending',clock_timestamp()+interval '24 hours') "
                "ON CONFLICT (authorization_space_ref,conversation_id,owner_source,principal_id,request_key) "
                "DO NOTHING RETURNING *",
                (
                    str(new_uuidv7_v1()),
                    *key,
                    payload.request_key,
                    payload.filename,
                    payload.media_type,
                    payload.size_bytes,
                    payload.sha256,
                    payload.sha256,
                ),
            )
            if row is None:
                row = await tx.fetch_one(
                    "SELECT a.expected_sha256," + _FIELDS + VISIBLE_ATTACHMENTS + "AND a.request_key=%s",
                    (*key, payload.request_key),
                )
            if row is None:
                raise ConversationServiceError(ErrorCode.CONVERSATION_NOT_FOUND)
            file = _data(row)
            if (file.filename, file.media_type, file.size_bytes, row["expected_sha256"]) != (
                payload.filename,
                payload.media_type,
                payload.size_bytes,
                payload.sha256,
            ):
                raise ConversationServiceError(ErrorCode.IDEMPOTENCY_CONFLICT)
            return file

    async def get(self, owner: TaskOwner, conversation_id: str, ref: str) -> AttachmentData:
        """仅返回当前归属下未过期、会话未删除的附件元数据。"""
        async with self._database.transaction(read_only=True) as tx:
            return _data(
                await tx.fetch_one(
                    "SELECT " + _FIELDS + VISIBLE_ATTACHMENTS + "AND a.attachment_ref=%s",
                    (*attachment_owner_key(owner, conversation_id), ref),
                )
            )

    async def put(
        self, owner: TaskOwner, file: AttachmentData, digest: str, chunks: AsyncIterable[bytes]
    ) -> AttachmentData:
        """在事务内复核归属并锁定附件，写入分块后固定摘要；已完成上传的原件仅接受同摘要重传。"""
        async with self._database.transaction() as tx:
            current = _data(
                await tx.fetch_one(
                    "SELECT " + _FIELDS + VISIBLE_ATTACHMENTS
                    + "AND a.attachment_ref=%s FOR SHARE OF c FOR UPDATE OF a",
                    (*attachment_owner_key(owner, file.conversation_id), file.attachment_ref),
                )
            )
            if current.state != "pending":
                if current.sha256 != digest:
                    raise ConversationServiceError(ErrorCode.REQUEST_BODY_INVALID)
                return current
            part = 0
            async for content in chunks:
                await tx.execute(
                    "INSERT INTO conversation_attachment_chunks(attachment_ref,part,content) VALUES (%s,%s,%s)",
                    (file.attachment_ref, part, content),
                )
                part += 1
            return _data(
                await tx.fetch_one(
                    "UPDATE conversation_attachments SET state='ready',sha256=%s WHERE attachment_ref=%s RETURNING *",
                    (digest, file.attachment_ref),
                )
            )

    async def chunks(self, owner: TaskOwner, file: AttachmentData) -> AsyncIterator[bytes]:
        """逐块重查会话归属和原件可读状态；附件失效或缺块时中断读取。"""
        part, sent = 0, 0
        while sent < file.size_bytes:
            async with self._database.transaction(read_only=True) as tx:
                row = await tx.fetch_one(
                    "SELECT (SELECT content FROM conversation_attachment_chunks b "
                    "WHERE b.attachment_ref=a.attachment_ref AND b.part=%s) AS content"
                    + VISIBLE_ATTACHMENTS
                    + "AND a.attachment_ref=%s AND a.state IN ('ready','attached')",
                    (part, *attachment_owner_key(owner, file.conversation_id), file.attachment_ref),
                )
            if row is None or row["content"] is None:
                raise ConversationServiceError(ErrorCode.CONVERSATION_NOT_FOUND)
            content = bytes(row["content"])
            sent += len(content)
            part += 1
            yield content
