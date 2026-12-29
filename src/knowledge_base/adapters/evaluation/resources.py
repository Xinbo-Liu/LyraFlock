"""从本次 Linux 评测进程读取真实 CPU、RSS 和检索在途峰值；外部模型服务资源不混入。"""

from __future__ import annotations

import os
import sys
import time

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.evaluation.ending import EvaluationRunResourceObservationV1


class EvaluationProcessResourcesV1:
    """覆盖本次资源装配到关闭的进程 CPU 差量与内核 RSS 峰值，结束取样只做一次。"""

    def __init__(self) -> None:
        if sys.platform != "linux":
            raise KnowledgeContractError("evaluation_resource_platform_unavailable")
        import resource

        self._started = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
        self._before = resource.getrusage(resource.RUSAGE_SELF)
        self._pid = os.getpid()
        self._concurrency: int | None = None
        self._finished: EvaluationRunResourceObservationV1 | None = None

    def observe_retrieval_concurrency(self, current: int) -> None:
        """调度器在实际查询开始和结束处通知在途数；不从配置并发数推定观测峰值。"""
        if type(current) is not int or current < 0 or self._finished is not None:
            raise KnowledgeContractError("evaluation_resource_measurement_invalid")
        if current > 0:
            self._concurrency = max(self._concurrency or 0, current)

    def finish(self) -> EvaluationRunResourceObservationV1:
        """固定进程资源退出后读取；重传复用同一观察，不重新计算不同结束时间。"""
        if os.getpid() != self._pid:
            raise KnowledgeContractError("evaluation_resource_process_changed")
        if self._finished is None:
            import resource

            after = resource.getrusage(resource.RUSAGE_SELF)
            self._finished = EvaluationRunResourceObservationV1(
                self._started, time.clock_gettime_ns(time.CLOCK_BOOTTIME),
                round((after.ru_utime - self._before.ru_utime) * 1_000_000_000),
                round((after.ru_stime - self._before.ru_stime) * 1_000_000_000),
                after.ru_maxrss * 1024, self._concurrency,
            )
        return self._finished
