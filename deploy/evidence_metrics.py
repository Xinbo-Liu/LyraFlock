"""按已读窗口汇总登记终态及耗时；指标维度不含业务引用、路径或自由文本。"""

from __future__ import annotations

from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field

from agent_contracts.observability.diagnostics import DiagnosticEventName, ModelGatewayPhase
from agent_contracts.observability.http import HTTP_EDGE_REQUEST_COMPLETED_EVENT, HTTP_SERVER_REQUEST_COMPLETED_EVENT
from agent_contracts.observability.task_authorization import is_task_authorization_measurement_v1

DURATION_LIMITS_MS = (10, 50, 100, 250, 500, 1000, 2000, 5000, 15000, 60000)
_TERMINALS = {
    HTTP_SERVER_REQUEST_COMPLETED_EVENT: "http.server", HTTP_EDGE_REQUEST_COMPLETED_EVENT: "http.edge",
    DiagnosticEventName.MODEL_PROVIDER_RESPONSE: "model.provider",
    DiagnosticEventName.UPSTREAM_HTTP_RESPONSE: "upstream.http",
    "model.generation.completed": "model.generation",
}
_RESULTS = {"success": "success", "succeeded": "success", "completed": "success", "failed": "failed",
            "degraded": "degraded", "rejected": "rejected", "denied": "rejected", "cancelled": "cancelled",
            "canceled": "cancelled", "disconnected": "disconnected"}


@dataclass
class Measure:
    """每个结果单独计数；无可用时长的终态仅进入结果分母。"""

    outcomes: Counter[str] = field(default_factory=Counter)
    durations: list[int] = field(default_factory=lambda: [0] * (len(DURATION_LIMITS_MS) + 1))

    def add(self, result: str, duration: object) -> None:
        self.outcomes[result] += 1
        if type(duration) is int and 0 <= duration <= 2**53 - 1:
            self.durations[bisect_left(DURATION_LIMITS_MS, duration)] += 1

    def document(self) -> dict[str, object]:
        return {"observations": self.outcomes.total(), "outcomes": dict(self.outcomes),
                "duration_count": sum(self.durations), "duration_buckets": self.durations}


class WindowMetrics:
    """从一次来源读取形成固定系列，提供窗口分母和无采样的延迟直方图。"""

    def __init__(self) -> None:
        self.series: dict[str, Measure] = defaultdict(Measure)

    def observe(self, record: Mapping[str, object]) -> None:
        name = record.get("event_name")
        if not isinstance(name, str):
            return
        context = record.get("context")
        facts = context if isinstance(context, Mapping) else record
        phase = facts.get("phase") or facts.get("stage")
        status = record.get("status")
        if not isinstance(status, str) or status == "started":
            return
        result = _RESULTS.get(status, "unknown")
        family = _TERMINALS.get(name)
        if (name == DiagnosticEventName.TASK_AUTHORIZATION and isinstance(phase, str)
                and is_task_authorization_measurement_v1(record)):
            family = "worker." + phase
            attempt = facts.get("attempt_count")
            if type(attempt) is int and attempt > 0:
                self.series["worker.retry." + phase].add(result, facts.get("duration_ms"))
        if name == HTTP_EDGE_REQUEST_COMPLETED_EVENT:
            code = record.get("http_status")
            if type(code) is not int or not 100 <= code <= 599:
                return
            result = "failed" if code >= 500 else "rejected" if code >= 400 else "success"
        elif name == DiagnosticEventName.MODEL_GATEWAY_PHASE and isinstance(phase, str) and phase in ModelGatewayPhase:
            family = f"model.{phase}"
        elif name == DiagnosticEventName.TASK_ANSWER_STREAM and phase in (
            "summary",
            "transport_summary",
            "first_publish",
        ):
            family = f"stream.{phase}"
            if phase == "summary":
                reason = facts.get("end_reason")
                if reason in ("cancelled", "rejected", "failed"):
                    result = str(reason)
                first = facts.get("attempt_first_content_ms")
                if first is not None:
                    self.series["stream.first_content"].add(result, first)
        if family is not None:
            self.series[family].add(result, facts.get("duration_ms"))

    def merge(self, other: WindowMetrics) -> None:
        """汇总互不重叠的发布窗口，各样本仅解析一次。"""
        for name, group in other.series.items():
            total = self.series[name]
            total.outcomes.update(group.outcomes)
            total.durations = [a + b for a, b in zip(total.durations, group.durations, strict=True)]

    def document(self) -> dict[str, object]:
        return {"duration_upper_bounds_ms": [*DURATION_LIMITS_MS, None],
                "series": {name: measure.document() for name, measure in sorted(self.series.items())}}
