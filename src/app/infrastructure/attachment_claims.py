"""会话附件的可见范围与事务内认领。调用方负责把消息、任务和认领一起提交。"""

from dataclasses import dataclass

from app.application.tasks.errors import TaskConflict
from app.application.tasks.models import TaskOwner
from app.infrastructure.postgres import PostgresTransaction
from app.schemas.attachments import MessageAttachment

VISIBLE_ATTACHMENTS = """ FROM conversation_attachments a INNER JOIN conversations c
    USING(authorization_space_ref,conversation_id)
    WHERE a.authorization_space_ref=%s AND a.conversation_id=%s AND a.owner_source=%s AND a.principal_id=%s
    AND c.deleted_at IS NULL AND (a.expires_at IS NULL OR a.expires_at>clock_timestamp()) """


def attachment_owner_key(owner: TaskOwner, conversation_id: str) -> tuple[str, ...]:
    return owner.namespace, conversation_id, owner.source, owner.principal_id


@dataclass(frozen=True, slots=True)
class ClaimedAttachments:
    """同一批持锁原件的消息投影与内容版本。不能用一次目录读代替认领。"""

    messages: tuple[MessageAttachment, ...]
    versions: tuple[tuple[str, str], ...]


async def claim_attachments(
    tx: PostgresTransaction, owner: TaskOwner, conversation_id: str, refs: tuple[str, ...],
) -> ClaimedAttachments:
    """同一任务的全部附件与消息同时生效；已采用原件可在同一会话的新任务中重用。"""
    rows = await tx.fetch_all(
        "SELECT a.attachment_ref,a.filename,a.sha256"
        + VISIBLE_ATTACHMENTS
        + "AND a.attachment_ref=ANY(%s) AND a.state IN ('ready','attached') "
        "ORDER BY a.attachment_ref FOR UPDATE OF a FOR SHARE OF c",
        (*attachment_owner_key(owner, conversation_id), list(refs)),
    )
    if len(rows) != len(refs):
        raise TaskConflict("attachment_unavailable")
    await tx.execute(
        "UPDATE conversation_attachments SET state='attached',expires_at=NULL "
        "WHERE state='ready' AND attachment_ref=ANY(%s)",
        (list(refs),),
    )
    if any(not row["sha256"] for row in rows):
        raise TaskConflict("attachment_unavailable")
    locked = {row["attachment_ref"]: row for row in rows}
    # 按引用排序取锁，但确认序号、消息投影和模型目录始终保留用户选择的顺序。
    return ClaimedAttachments(
        tuple(MessageAttachment(attachment_ref=ref, filename=locked[ref]["filename"]) for ref in refs),
        tuple((ref, locked[ref]["sha256"]) for ref in refs),
    )
