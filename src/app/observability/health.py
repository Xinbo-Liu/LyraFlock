"""累计观测管线自身的有界故障，并提供不经过 logger 的只读健康快照。

本模块是事件校验、级别过滤、时钟/随机源和日志 sink 的唯一内部健康真源。记录路径只更新
进程内固定枚举计数，不格式化日志、不读取异常文本，也不调用任何观测 emitter，避免观测故障
递归触发同一条失败链。计数达到机器日志协议上限后饱和，不能因长期进程产生无界整数。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from threading import Lock
from time import monotonic
from types import MappingProxyType
from typing import Final

from agent_contracts.observability.http import MAX_STRUCTURED_LOG_INTEGER


class ObservabilityEmitResult(StrEnum):
    """一次观测尝试的闭集结果，也是内部健康计数的唯一分类。"""

    ACCEPTED = "accepted"
    QUEUED = "queued"
    QUEUE_FULL = "queue_full"
    OUTPUT_CLOSED = "output_closed"
    SHUTDOWN_DROPPED = "shutdown_dropped"
    INVALID_EVENT = "invalid_event"
    SINK_FAILURE = "sink_failure"
    DISABLED_LEVEL = "disabled_level"
    CLOCK_FAILURE = "clock_failure"
    ID_FAILURE = "id_failure"
    CONTEXT_FAILURE = "context_failure"


_FAILURE_RESULTS: Final[tuple[ObservabilityEmitResult, ...]] = tuple(
    result for result in ObservabilityEmitResult
    if result not in (ObservabilityEmitResult.ACCEPTED, ObservabilityEmitResult.QUEUED)
)
_FAILURE_RESULT_INDEX: Final[MappingProxyType[ObservabilityEmitResult, int]] = MappingProxyType(
    {result: index for index, result in enumerate(_FAILURE_RESULTS)}
)
FAULT_WINDOW_SECONDS: Final = 60


@dataclass(frozen=True, slots=True)
class ObservabilityFailureCount:
    """单个固定失败分类的饱和累计值。"""

    result: ObservabilityEmitResult
    count: int

    def __post_init__(self) -> None:
        """拒绝成功分类、布尔伪装和协议范围外计数，非法输入抛出 ``ValueError``。"""

        if self.result not in _FAILURE_RESULT_INDEX:
            raise ValueError("观测失败计数只能使用失败结果分类")
        if type(self.count) is not int or not 0 <= self.count <= MAX_STRUCTURED_LOG_INTEGER:
            raise ValueError("观测失败计数必须是协议范围内非负整数")


@dataclass(frozen=True, slots=True)
class ObservabilityHealth:
    """进程内观测管线在读取瞬间的不可变健康快照。

    ``failure_counts`` 始终按 ``ObservabilityEmitResult`` 声明顺序包含全部失败分类，包括尚未发生的
    零值分类；因此运维投影不需要维护另一份类别目录。各分类分别饱和，总数按机器日志整数协议饱和，
    不会因测试注入的更低单项上限而丢失不同类别之间的累计事实。
    """

    total_failures: int
    failure_counts: tuple[ObservabilityFailureCount, ...]
    degraded: bool
    last_fault_age_ms: int | None = None

    def __post_init__(self) -> None:
        """验证分类完整、有序且无重复，总数等于分类和的饱和值；不一致时抛出 ``ValueError``。"""

        if not isinstance(self.failure_counts, tuple):
            raise ValueError("观测健康分类必须使用不可变 tuple")
        if tuple(item.result for item in self.failure_counts) != _FAILURE_RESULTS:
            raise ValueError("观测健康快照必须按固定顺序完整覆盖失败分类")
        expected_total = min(
            MAX_STRUCTURED_LOG_INTEGER,
            sum(item.count for item in self.failure_counts),
        )
        if type(self.total_failures) is not int or self.total_failures != expected_total:
            raise ValueError("观测健康总数必须等于分类累计的协议饱和值")

    def count(self, result: ObservabilityEmitResult) -> int:
        """读取指定失败分类的饱和累计值；``ACCEPTED`` 不参与失败累计，返回零。"""

        if result not in _FAILURE_RESULT_INDEX:
            return 0
        index = _FAILURE_RESULT_INDEX[result]
        return self.failure_counts[index].count


class _ObservabilityHealthAccumulator:
    """以短临界区维护固定长度计数数组，不持有事件或异常对象。"""

    def __init__(self, *, maximum_count: int = MAX_STRUCTURED_LOG_INTEGER) -> None:
        """创建空累计器。

        参数:
            maximum_count（int）表示每个失败分类使用的饱和上限；生产固定使用机器日志整数上限，
                测试可注入更小正整数验证单项饱和行为。

        异常:
            ValueError: 上限不是正整数或超过机器日志协议上限时抛出。
        """

        if type(maximum_count) is not int or not 0 < maximum_count <= MAX_STRUCTURED_LOG_INTEGER:
            raise ValueError("观测健康累计上限必须是机器日志范围内的正整数")
        self._maximum_count = maximum_count
        self._counts = [0] * len(_FAILURE_RESULTS)
        self._last_fault: float | None = None
        self._lock = Lock()

    def record(self, result: ObservabilityEmitResult) -> None:
        """原子累加已分类的失败结果，在单项上限处饱和；成功结果不改变健康状态。"""

        if result not in _FAILURE_RESULT_INDEX:
            return
        index = _FAILURE_RESULT_INDEX[result]
        with self._lock:
            if result is not ObservabilityEmitResult.DISABLED_LEVEL:
                self._last_fault = monotonic()
            current = self._counts[index]
            if current < self._maximum_count:
                self._counts[index] = current + 1

    def snapshot(self) -> ObservabilityHealth:
        """复制固定长度计数，形成与后续写入隔离、总数和分类均受协议上限约束的不可变快照。"""

        with self._lock:
            counts = tuple(self._counts)
            age = None if self._last_fault is None else max(0.0, monotonic() - self._last_fault)
        total = min(MAX_STRUCTURED_LOG_INTEGER, sum(counts))
        return ObservabilityHealth(
            total_failures=total,
            degraded=age is not None and age < FAULT_WINDOW_SECONDS,
            last_fault_age_ms=None if age is None else int(age * 1000),
            failure_counts=tuple(
                ObservabilityFailureCount(result=result, count=counts[index])
                for index, result in enumerate(_FAILURE_RESULTS)
            ),
        )


_PROCESS_OBSERVABILITY_HEALTH = _ObservabilityHealthAccumulator()


def record_observability_result(result: ObservabilityEmitResult) -> ObservabilityEmitResult:
    """记录已分类的观测失败并原样返回结果。

    累计器发生普通异常时只放弃该次计数，不调用 logger、不读取原事件，避免递归触发观测故障。
    """

    try:
        _PROCESS_OBSERVABILITY_HEALTH.record(result)
    except Exception:
        return result
    return result


def snapshot_observability_health() -> ObservabilityHealth:
    """读取当前进程的不可变分类累计值，不包含消息、路径、载荷或异常对象。"""

    return _PROCESS_OBSERVABILITY_HEALTH.snapshot()


__all__ = (
    "ObservabilityEmitResult",
    "ObservabilityFailureCount",
    "ObservabilityHealth",
    "record_observability_result",
    "snapshot_observability_health",
)
