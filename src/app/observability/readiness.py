"""把进程观测健康适配为非阻断 readiness 组件，不让应用聚合层读取具体日志状态。"""

from __future__ import annotations

from app.observability.health import FAULT_WINDOW_SECONDS, snapshot_observability_health
from app.observability.logger import active_output_statistics
from app.schemas.health import ReadinessCheck, ReadinessCheckStatus, ReadinessData, ReadinessStatus

_OBSERVABILITY_CHECK_REF = "observability"
_OBSERVABILITY_HEALTHY_REASON = "OBSERVABILITY_HEALTHY"
_OBSERVABILITY_DEGRADED_REASON = "OBSERVABILITY_DEGRADED"


class ObservabilityReadinessComponent:
    """把进程内观测健康快照投影成非阻断、无动态文本的公开 readiness 检查。

    状态采用固定原因码。已授权的诊断响应可附带当前进程的有限计数。
    """

    @property
    def check_refs(self) -> tuple[str, ...]:
        """返回唯一的 ``observability`` 检查身份。"""

        return (_OBSERVABILITY_CHECK_REF,)

    async def check_readiness(self) -> ReadinessData:
        """最近一分钟有故障或输出停滞满一分钟时显示 degraded。"""

        health = snapshot_observability_health()
        oldest_ms = active_output_statistics().get("oldest_ms", 0)
        degraded = health.degraded or oldest_ms >= FAULT_WINDOW_SECONDS * 1000
        status = ReadinessCheckStatus.DEGRADED if degraded else ReadinessCheckStatus.READY
        reason_code = _OBSERVABILITY_DEGRADED_REASON if degraded else _OBSERVABILITY_HEALTHY_REASON
        return ReadinessData(
            status=(ReadinessStatus.DEGRADED if degraded else ReadinessStatus.READY),
            checks=(
                ReadinessCheck(
                    check_ref=_OBSERVABILITY_CHECK_REF,
                    status=status,
                    required=False,
                    reason_code=reason_code,
                ),
            ),
        )


def diagnostic_output_header() -> str:
    """为已授权的就绪探测生成进程内计数，不触发新的日志写入。"""
    health = snapshot_observability_health()
    values = active_output_statistics()
    values.update({item.result.value: item.count for item in health.failure_counts})
    if health.last_fault_age_ms is not None:
        values["last_fault_age_ms"] = health.last_fault_age_ms
    return ", ".join(f"{key}={value}" for key, value in values.items())
