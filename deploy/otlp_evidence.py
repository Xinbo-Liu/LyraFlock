"""从受限证据事件生成 OTLP/HTTP JSON；仅编码已观察的日志、Span 和父级。"""

from collections import defaultdict
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from agent_contracts.observability.trace_context import wire_id
from deploy.evidence_contracts import normalize_evidence_rfc3339_timestamp
from deploy.support_evidence import project_support_events

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_SEVERITY = {"debug": 5, "info": 9, "warning": 13, "error": 17, "critical": 21}


type ResourceKey = tuple[str, str | None]
type OtlpRow = dict[str, Any]


def _attribute(key: str, value: str) -> dict[str, object]:
    return {"key": key, "value": {"stringValue": value}}


def otlp_evidence(events: object) -> dict[str, object]:
    """按服务和发布分组。仅有终态时，使用该事件报告的单调时长还原 Span 起点。"""
    logs: dict[ResourceKey, list[OtlpRow]] = defaultdict(list)
    spans: dict[ResourceKey, list[OtlpRow]] = defaultdict(list)
    started: dict[tuple[ResourceKey, str, str], int] = {}
    for instant, row in sorted(((normalize_evidence_rfc3339_timestamp(event["occurred_at"]), event)
                                for event in project_support_events(events)), key=lambda item: item[0]):
        details, trace = row["details"], row.get("trace_id")
        if not isinstance(trace, str):
            continue
        group: ResourceKey = (row.get("service") or row["source"], row.get("release_id"))
        name = row["kind"]
        delta = instant - _EPOCH
        nanos = (delta.days * 86_400_000_000 + delta.seconds * 1_000_000 + delta.microseconds) * 1000
        trace_id = wire_id(trace)
        log: OtlpRow = {"timeUnixNano": str(nanos), "body": {"stringValue": name}, "traceId": trace_id,
               "attributes": [_attribute("lyraflock.trace_ref", trace)]}
        level = details.get("level")
        if level in _SEVERITY:
            log.update(severityNumber=_SEVERITY[level], severityText=level)
        span = details.get("span_id")
        if isinstance(span, str):
            log["spanId"] = wire_id(span, span=True)
        logs[group].append(log)
        if not isinstance(span, str):
            continue
        key = (group, trace_id, span)
        state = details.get("state") or details.get("status")
        if state in ("started", "running") or name.endswith((".started", ".request")):
            started.setdefault(key, nanos)
            continue
        duration = details.get("duration_ms")
        start = started.pop(key, None)
        if start is None and type(duration) is int:
            start = max(0, nanos - duration * 1_000_000)
        if start is None or start > nanos:
            continue
        terminal: OtlpRow = {
            "name": name,
            "traceId": trace_id,
            "spanId": log["spanId"],
            "startTimeUnixNano": str(start),
            "endTimeUnixNano": str(nanos),
            "attributes": [_attribute("lyraflock.trace_ref", trace)],
            "kind": 2
            if name.startswith("http.server.")
            else 3
            if name.startswith(("http.client.", "upstream.http."))
            else 1,
        }
        if isinstance(details.get("parent_span_id"), str):
            terminal["parentSpanId"] = wire_id(details["parent_span_id"], span=True)
        if state == "failed":
            terminal["status"] = {"code": 2}
        spans[group].append(terminal)

    def resources(groups: Mapping[ResourceKey, list[OtlpRow]], scope: str, field: str) -> list[OtlpRow]:
        result = []
        for (service, release), rows in groups.items():
            attributes = [_attribute("service.name", f"lyraflock.{service}")]
            if release:
                attributes.append(_attribute("lyraflock.release.id", release))
            result.append(
                {
                    "resource": {"attributes": attributes},
                    scope: [{"scope": {"name": "lyraflock.evidence"}, field: rows}],
                }
            )
        return result

    return {"logs": {"resourceLogs": resources(logs, "scopeLogs", "logRecords")},
            "traces": {"resourceSpans": resources(spans, "scopeSpans", "spans")}}
