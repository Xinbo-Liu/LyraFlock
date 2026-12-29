"""单次知识读取的数量与阶段耗时；只观测资源操作，不保存正文、凭据或授权结论。"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import perf_counter_ns
from typing import Literal, get_args

KnowledgeReadPhase = Literal["identity", "selection", "dependency", "connection", "connection_reuse",
                             "full_guard", "policy_page", "body_read"]
KNOWLEDGE_READ_PHASES: tuple[KnowledgeReadPhase, ...] = get_args(KnowledgeReadPhase)
KNOWLEDGE_READ_METRICS = frozenset({*(phase + suffix for phase in KNOWLEDGE_READ_PHASES
                                    for suffix in ("_count", "_ms")), "material_count"})
KNOWLEDGE_READ_DURATIONS = frozenset(phase + "_ms" for phase in KNOWLEDGE_READ_PHASES)


@dataclass
class KnowledgeReadMetrics:
    """内部累计纳秒，输出一次换算毫秒；计数属于当前收集范围，不向外层自动汇总。"""

    counts: dict[str, int] = field(default_factory=dict)
    elapsed_ns: dict[str, int] = field(default_factory=dict)
    materials: int = 0

    def snapshot(self) -> dict[str, int | float]:
        """返回各阶段次数和毫秒耗时；保留不足一毫秒的精度，材料项单独计数。"""
        values: dict[str, int | float] = {"material_count": self.materials}
        for phase in KNOWLEDGE_READ_PHASES:
            values[phase + "_count"] = self.counts.get(phase, 0)
            values[phase + "_ms"] = self.elapsed_ns.get(phase, 0) / 1_000_000
        return values


_CURRENT: ContextVar[KnowledgeReadMetrics | None] = ContextVar("knowledge_read_metrics", default=None)
TASK_RECOVERY_ATTEMPT: ContextVar[int] = ContextVar("task_recovery_attempt", default=0)


@contextmanager
def collect_knowledge_read_metrics() -> Iterator[KnowledgeReadMetrics]:
    """为当前上下文创建计量对象；退出时恢复外层绑定，已采集数值仍可读取。"""
    values = KnowledgeReadMetrics()
    token = _CURRENT.set(values)
    try:
        yield values
    finally:
        _CURRENT.reset(token)


@contextmanager
def measure_knowledge_read(phase: KnowledgeReadPhase, *, materials: int = 0) -> Iterator[None]:
    """记录真实发起的操作，包括失败耗时；无观测范围时不采集时钟。"""
    values = _CURRENT.get()
    if values is None:
        yield
        return
    started = perf_counter_ns()
    values.counts[phase] = values.counts.get(phase, 0) + 1
    values.materials += materials
    try:
        yield
    finally:
        values.elapsed_ns[phase] = values.elapsed_ns.get(phase, 0) + max(0, perf_counter_ns() - started)
