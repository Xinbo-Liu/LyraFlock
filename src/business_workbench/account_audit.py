"""工作台账号管理审计，记录可信来源、目标与提交的修订变化。"""

from typing import get_args
from uuid import uuid4

from agent_contracts.foundation.references import is_safe_trace_reference
from agent_contracts.observability.audit import AUDIT_RETENTION_SECONDS
from agent_contracts.observability.audit import AccountAction as AccountAction
from app.infrastructure.postgres import PostgresTransaction
from app.schemas.common import StrictSchema

RETENTION_US = AUDIT_RETENTION_SECONDS * 1_000_000
_ACTION_VALUES = ",".join(f"'{action}'" for action in get_args(AccountAction.__value__))
AUDIT_DDL = (
    f"""CREATE TABLE account_audit (
        audit_ref TEXT COLLATE "C" PRIMARY KEY, occurred_at BIGINT NOT NULL,
        trace_id TEXT COLLATE "C" NOT NULL, actor_ref TEXT COLLATE "C",
        account_ref TEXT COLLATE "C" NOT NULL REFERENCES account(account_ref),
        action TEXT NOT NULL CHECK(action IN ({_ACTION_VALUES})),
        previous_revision BIGINT NOT NULL CHECK(previous_revision>=0),
        revision BIGINT NOT NULL CHECK(revision=previous_revision+1),
        UNIQUE(account_ref,action,revision))""",
    "CREATE INDEX account_audit_time ON account_audit(occurred_at DESC,audit_ref DESC)",
    "CREATE INDEX account_audit_trace ON account_audit(trace_id)",
)


class AccountAuditEntry(StrictSchema):
    """已提交的账号管理动作。宿主维护时无会话操作者引用。"""

    audit_ref: str
    occurred_at: int
    trace_id: str
    actor_ref: str | None
    account_ref: str
    action: AccountAction
    previous_revision: int
    revision: int


async def append_account_audit(
    db: PostgresTransaction, *, now_us: int, trace_id: str | None, actor_ref: str | None,
    account_ref: str, action: AccountAction, revision: int,
) -> None:
    """使用变更所属事务。时间为 UTC 微秒，旧修订不补造历史。"""
    if trace_id is not None and not is_safe_trace_reference(trace_id):
        raise ValueError("account_audit_trace_invalid")
    await db.execute("DELETE FROM account_audit WHERE occurred_at<=%s", (now_us - RETENTION_US,))
    await db.execute("INSERT INTO account_audit VALUES (%s,%s,%s,%s,%s,%s,%s,%s)", (
        uuid4().hex, now_us, trace_id or f"trc_{uuid4().hex}", actor_ref, account_ref, action, revision - 1, revision,
    ))
