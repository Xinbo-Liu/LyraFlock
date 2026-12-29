"""从同次 evidence 快照导出已登记元数据，对未知事件只交付数量和出现位置。"""

from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import asdict
from typing import Any

from agent_contracts.observability.http import (
    GATEWAY_EDGE_FIELDS,
    HTTP_EDGE_REQUEST_COMPLETED_EVENT,
    is_valid_gateway_edge_http_event,
)
from agent_contracts.observability.runtime_logs import REGISTERED_RUNTIME_EVENTS_V1, project_runtime_log_record_v1


def _stdout_details(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        return {}
    if value.get("event_name") == HTTP_EDGE_REQUEST_COMPLETED_EVENT:
        fields = {key: value[key] for key in GATEWAY_EDGE_FIELDS if key in value}
        return fields if is_valid_gateway_edge_http_event(fields) else {}
    projected = project_runtime_log_record_v1(value)
    if projected.get("parse_status") != "registered":
        return {}
    if "locations" in projected:
        projected["locations"] = [asdict(item) for item in projected["locations"]]
    return projected


def support_evidence(snapshot: Mapping[str, object]) -> dict[str, object]:
    """保留采集身份和覆盖状态，归并未登记的 stdout 名称，并舍去日志和异常正文。"""
    result = dict(snapshot)
    result["support_projection"] = "registered_metadata/v1"
    original = snapshot.get("aggregates")
    if not isinstance(original, Mapping):
        raise ValueError("support_evidence_aggregates_invalid")
    aggregates = dict(original)
    for source, aggregate in aggregates.items():
        if source.startswith("stdout.") and isinstance(aggregate, Mapping):
            counts: Counter[str] = Counter()
            for kind, count in aggregate.get("by_kind", {}).items():
                counts[kind if kind in REGISTERED_RUNTIME_EVENTS_V1 else "unregistered"] += count
            aggregates[source] = {**aggregate, "by_kind": dict(counts)}
    result["aggregates"] = aggregates
    if "events" in snapshot:
        result["events"] = list(project_support_events(snapshot["events"]))
    return result


def project_support_events(rows: object) -> Iterator[dict[str, Any]]:
    """逐条投影允许交付的元数据，供支持包和 OTLP 编码共同使用。"""
    if not isinstance(rows, list):
        raise ValueError("support_evidence_events_invalid")
    for event in rows:
        if not isinstance(event, Mapping):
            raise ValueError("support_evidence_event_invalid")
        row = {k: event[k] for k in ("source", "service", "release_id", "occurred_at", "trace_id") if k in event}
        source = row.get("source")
        if isinstance(source, str) and source.startswith("stdout."):
            details = _stdout_details(event.get("details"))
            kind = details.get("event_name") or details.get("event")
            row.update(kind=kind or "unregistered", details=details or {"projection": "unregistered"})
        elif source in ("account_postgres", "conversation_postgres"):
            details = event.get("details", {})
            row.update(kind=event["kind"], details={k: details[k] for k in (
                "event_type", "result", "result_code", "error_code", "http_status") if k in details})
        else:
            row.update(kind="unregistered", details={"projection": "unregistered"})
        yield row
