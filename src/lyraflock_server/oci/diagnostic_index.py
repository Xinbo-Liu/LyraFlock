"""查询实例的临时安全事件索引。索引代次、查询窗口和筛选身份共同约束续页。"""

import os
import re
import sqlite3
import time
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import TypeAdapter

from agent_contracts.observability.runtime_logs import (
    RUNTIME_NORMAL_SUMMARY_EVENTS_V1,
    LogReadStateV1,
    OciLogRetentionV1,
    RuntimeLogEventV1,
    RuntimeLogPageV1,
    RuntimeLogQueryV1,
    RuntimeOverviewV1,
    RuntimeServiceSummaryV1,
)
from lyraflock_server.diagnostic_query import (
    ResponseBudget,
    decode_cursor,
    encode_cursor,
    json_bytes,
    match_event,
)

INDEX = Path("/run/lyraflock-diagnostics/events.sqlite")
RETENTION = OciLogRetentionV1(7 * 24 * 3600, 16000, "container_index")
POLL_SECONDS = 3
STALE_SECONDS = 60
_TOKEN = re.compile(r"oci_([0-9a-f]{16})_([0-9]{1,19})_([0-9]{1,19})")
_EVENT = TypeAdapter(RuntimeLogEventV1)


def open_index(*, writer: bool = False) -> sqlite3.Connection:
    """读取身份只能打开已经建立的索引。采集者独占写入，读取者在事务内观察同一快照。"""
    db = sqlite3.connect(f"file:{INDEX}?mode={'rwc' if writer else 'ro'}", uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    if not writer:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
    return db


def initialize(db: sqlite3.Connection, sources: Mapping[tuple[str, str], str]) -> None:
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS generation (epoch TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sources (
            unit TEXT PRIMARY KEY, source TEXT NOT NULL, state TEXT NOT NULL, cid TEXT, logs TEXT NOT NULL,
            checked REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
            stamp INTEGER NOT NULL, source TEXT NOT NULL, payload BLOB NOT NULL
        );
        CREATE INDEX IF NOT EXISTS event_time ON events(stamp,seq);
        DELETE FROM events;
        DELETE FROM sources;
        DELETE FROM generation;
    """)
    db.execute("INSERT INTO generation VALUES (?)", (os.urandom(8).hex(),))
    db.executemany(
        "INSERT INTO sources VALUES(?,?,'unavailable',NULL,'collecting',0)",
        [("/".join(scope), source) for scope, source in sources.items()],
    )
    db.commit()


def nanoseconds(value: datetime) -> int:
    return int(value.timestamp()) * 10**9 + value.microsecond * 1000


def instant(stamp: int) -> datetime:
    seconds, nanos = divmod(stamp, 10**9)
    return datetime.fromtimestamp(seconds, UTC).replace(microsecond=nanos // 1000)


def source_status(db: sqlite3.Connection, source: str | None = None) -> tuple[list[sqlite3.Row], list[str]]:
    rows = db.execute("SELECT * FROM sources WHERE (? IS NULL OR source=?) ORDER BY unit", (source, source)).fetchall()
    stale = time.time() - STALE_SECONDS
    return rows, [r["unit"] for r in rows if r["logs"] != "ready" or r["checked"] < stale]


def read_events(
    db: sqlite3.Connection, query: RuntimeLogQueryV1, overview: RuntimeOverviewV1 | None
) -> RuntimeLogPageV1:
    started = time.monotonic()
    now = datetime.now(UTC)
    cursor = decode_cursor(query)
    since = datetime.fromisoformat(cursor["since"]) if cursor else query.since or now - timedelta(days=1)
    until = datetime.fromisoformat(cursor["until"]) if cursor and query.direction == "older" else query.until or now
    if (
        since.utcoffset() is None
        or until.utcoffset() is None
        or until > now + timedelta(seconds=5)
        or since > until
        or (not cursor or query.direction == "older")
        and until - since > timedelta(days=7, seconds=5)
    ):
        raise ValueError("diagnostics_time_range_invalid")
    since = max(since, now - timedelta(seconds=RETENTION.maximum_age_seconds))
    page = RuntimeLogPageV1([], "empty", since, until)
    if since > until:
        return replace(page, state="cursor_expired", reason="log_cursor_expired")
    (epoch,) = db.execute("SELECT epoch FROM generation").fetchone()
    ceiling = db.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
    anchor = 0
    snapshot = ceiling
    if cursor:
        token = _TOKEN.fullmatch(cursor["cursor"])
        if not token:
            raise ValueError("diagnostics_cursor_invalid")
        anchor, snapshot = int(token[2]), int(token[3])
        if max(anchor, snapshot) >= 2**63:
            raise ValueError("diagnostics_cursor_invalid")
        if (
            token[1] != epoch
            or (
                anchor
                and not db.execute(
                    "SELECT 1 FROM events WHERE seq=?",
                    (anchor,),
                ).fetchone()
            )
        ):
            return replace(page, state="cursor_expired", reason="log_cursor_expired")

    def position(seq: int, direction: str, high: int) -> str:
        return encode_cursor(f"oci_{epoch}_{seq}_{high}", query=query, since=since, until=until, direction=direction)

    sources, missing = source_status(db, query.source)
    page.missing_sources.extend(missing)
    # 历史页固定首读时的序号上界。增量按采集序号读取，较晚回补的其他来源也能送达。
    clause = "stamp BETWEEN ? AND ?"
    params: list[int | str] = [nanoseconds(since), nanoseconds(until) + 999]
    if query.source:
        clause += " AND source=?"
        params.append(query.source)
    if query.direction == "older":
        clause += " AND seq<=?"
        params.append(snapshot)
        if anchor:
            clause += " AND (stamp,seq)<(SELECT stamp,seq FROM events WHERE seq=?)"
            params.append(anchor)
        order = "stamp DESC,seq DESC"
    else:
        clause += " AND seq>?"
        params.append(anchor)
        order = "seq"
    rows = db.execute("SELECT seq,payload FROM events WHERE " + clause + " ORDER BY " + order + " LIMIT 10001", params)
    budget = ResponseBudget(page, query, overview)
    summaries: dict[tuple[str, str, str, str], RuntimeServiceSummaryV1] = {}
    count, last = 0, anchor
    continuation = None
    for seq, payload in rows:
        if count >= 10000 or time.monotonic() - started >= 5:
            continuation = "scan_limit_reached" if count >= 10000 else "collection_budget_reached"
            break
        if len(page.events) >= query.limit:
            continuation = "page_limit_reached"
            break
        event = match_event(_EVENT.validate_json(payload), query)
        if (
            event
            and event.event in RUNTIME_NORMAL_SUMMARY_EVENTS_V1
            and event.parse_status == "registered"
            and event.level in ("info", "debug")
            and event.unit
            and not any(
                (
                    event.operation_ref,
                    event.task_ref,
                    event.agent_task_ref,
                    event.trace_id,
                    event.worker_failures,
                )
            )
        ):
            key = event.source, event.unit, event.event, event.level
            old = summaries.get(key)
            item = RuntimeServiceSummaryV1(
                *key,
                1 if old is None else old.count + 1,
                min(event.timestamp, old.first_at) if old else event.timestamp,
                max(event.timestamp, old.last_at) if old else event.timestamp,
            )
            cost = len(json_bytes(item)) - (len(json_bytes(old)) if old else -int(bool(summaries)))
            if not budget.include(cost):
                continuation = "collection_byte_budget_reached"
                break
            summaries[key] = item
        elif event:
            if not budget.include(len(json_bytes(event)) + int(bool(page.events))):
                continuation = "collection_byte_budget_reached"
                break
            page.events.append(event)
        count += 1
        last = seq
    reason = continuation
    state: LogReadStateV1 = "available" if page.events or summaries else "empty"
    if (not sources and not query.source) or missing:
        reason = reason or "log_sources_incomplete"
        state = (
            "partial" if page.events or summaries or any(r["unit"] not in missing for r in sources) else "unavailable"
        )
    if continuation:
        state = "partial"
    follow = (last if continuation else ceiling) if query.direction == "newer" else snapshot
    return replace(
        page,
        state=state,
        reason=reason,
        scanned_count=count,
        service_summaries=list(summaries.values()),
        elapsed_ms=int((time.monotonic() - started) * 1000),
        next_cursor=position(last, query.direction, snapshot) if continuation and last else None,
        follow_cursor=position(follow, "newer", ceiling),
    )
