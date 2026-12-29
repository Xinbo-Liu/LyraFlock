"""运行日志查询的筛选、游标绑定和响应预算，供不同部署读取同一公开合同。"""

import hashlib
import json
from dataclasses import asdict, replace
from datetime import datetime
from typing import Any

from agent_contracts.observability.journal_cursor import decode_journal_cursor, encode_journal_cursor
from agent_contracts.observability.runtime_logs import (
    RUNTIME_DIAGNOSTICS_RESPONSE_MAX_BYTES_V1,
    RuntimeCapacityTierV1,
    RuntimeDiagnosticExportV1,
    RuntimeLogEventV1,
    RuntimeLogPageV1,
    RuntimeLogQueryV1,
    RuntimeOverviewV1,
)


def query_identity(query: RuntimeLogQueryV1) -> str:
    """游标绑定筛选条件；时间窗口单独固定在游标中，跟随时仅推进结束时间。"""

    fields = {
        name: getattr(query, name)
        for name in ("level", "source", "trace_id", "operation_ref", "task_ref", "agent_task_ref")
    }
    if query.state is not None:
        fields["state"] = query.state
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def encode_cursor(raw: str, *, query: RuntimeLogQueryV1, since: datetime, until: datetime, direction: str) -> str:
    return encode_journal_cursor(
        raw, query=query_identity(query), since=since.isoformat(), until=until.isoformat(), direction=direction
    )


def decode_cursor(query: RuntimeLogQueryV1) -> dict[str, str] | None:
    if query.cursor is None:
        return None
    return decode_journal_cursor(query.cursor, query=query_identity(query), direction=query.direction)


def json_bytes(value: Any) -> bytes:
    """使用导出实际编码计量 UTF-8；每个候选只编码一次，不反复序列化累计事件。"""
    return json.dumps(
        asdict(value), default=lambda member: member.isoformat(), ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")


class ResponseBudget:
    """先计入分页元数据、可选运行概况和最长游标开销，再按完整事件和页内摘要增量计量。"""

    def __init__(
        self,
        page: RuntimeLogPageV1,
        query: RuntimeLogQueryV1,
        overview: RuntimeOverviewV1 | None,
        *,
        maximum: int = RUNTIME_DIAGNOSTICS_RESPONSE_MAX_BYTES_V1,
    ):
        self.maximum = maximum
        metadata = replace(
            page,
            state="partial",
            reason="collection_byte_budget_reached",
            scanned_count=10000,
            elapsed_ms=9999,
            next_cursor=encode_cursor(
                "_" * 768, query=query, since=page.since, until=page.until, direction=query.direction
            ),
            follow_cursor=encode_cursor("_" * 768, query=query, since=page.since, until=page.until, direction="newer"),
        )
        envelope = metadata if overview is None else RuntimeDiagnosticExportV1(overview, metadata)
        self.used = len(json_bytes(envelope)) + 1

    def include(self, additional: int) -> bool:
        """完整候选能纳入后才提交用量；拒绝时不消费其 journal 游标。"""
        if self.used + additional > self.maximum:
            return False
        self.used += additional
        return True


def match_event(event: RuntimeLogEventV1, query: RuntimeLogQueryV1) -> RuntimeLogEventV1 | None:
    """操作和任务必须命中同一身份组；返回完整批次并标出命中子项。"""
    if any(
        getattr(query, key) is not None and getattr(event, key) != getattr(query, key)
        for key in ("source", "level", "state")
    ):
        return None
    if query.agent_task_ref is not None:
        # 任务身份定位执行日志，显式 Trace 补齐未携带任务关联的链路记录。
        if event.agent_task_ref is not None:
            if event.agent_task_ref != query.agent_task_ref:
                return None
        elif event.trace_id != query.trace_id or event.trace_id is None:
            return None
    elif query.trace_id is not None and event.trace_id != query.trace_id:
        return None
    if query.operation_ref is None and query.task_ref is None:
        return event
    parent = (query.operation_ref is None or event.operation_ref == query.operation_ref) and (
        query.task_ref is None or event.task_ref == query.task_ref
    )
    failures = [
        replace(
            item,
            matched=(
                (query.operation_ref is None or item.operation_ref == query.operation_ref)
                and (query.task_ref is None or item.outbox_ref == query.task_ref)
            ),
        )
        for item in event.worker_failures
    ]
    return replace(event, worker_failures=failures) if parent or any(item.matched for item in failures) else None


CAPACITY_NAMES: dict[str, RuntimeCapacityTierV1] = {
    "NORMAL": "normal", "IMPORTS_PAUSED": "imports_paused", "WRITES_BLOCKED": "writes_blocked",
    "EMERGENCY": "emergency",
}
