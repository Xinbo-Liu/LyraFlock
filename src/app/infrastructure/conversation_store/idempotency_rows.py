"""把当前幂等 PostgreSQL 行解码为应用逻辑时间输入，不拥有事务或时间规则。"""

from __future__ import annotations

from datetime import datetime

from app.application.conversation.idempotency import message_idempotency_logical_time
from app.infrastructure.conversation_store.json_codec import load_datetime as _load_datetime
from app.infrastructure.conversation_store.json_codec import load_optional_datetime as _load_optional_datetime
from app.infrastructure.postgres import PostgresRow
from app.infrastructure.postgres.values import (
    optional_record_integer,
    required_record_integer,
)


def message_idempotency_logical_time_from_row(row: PostgresRow, observed_at: datetime) -> datetime:
    """从当前 PostgreSQL 行解析幂等时间，并交给应用层真源裁决逻辑高水位。"""
    return message_idempotency_logical_time(
        observed_at,
        created_at=_load_datetime(
            required_record_integer(row["created_at"], "message_idempotency_records.created_at"),
            field_name="message_idempotency_records.created_at",
        ),
        updated_at=_load_datetime(
            required_record_integer(row["updated_at"], "message_idempotency_records.updated_at"),
            field_name="message_idempotency_records.updated_at",
        ),
        heartbeat_at=_load_optional_datetime(
            optional_record_integer(row["heartbeat_at"], "message_idempotency_records.heartbeat_at"),
            field_name="message_idempotency_records.heartbeat_at",
        ),
    )
