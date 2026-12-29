"""隔离 Linux 知识运行时的同源 UTC 与 CLOCK_BOOTTIME 采样；不提供可暂停的时钟替代。"""

import time
from datetime import UTC, datetime


def sample_knowledge_clock() -> tuple[datetime, int]:
    """读取本次 UTC 与包含宿主休眠时间的内核时钟；平台不支持时明确拒绝知识执行。

    返回:
        tuple[datetime, int]: 当前 UTC 和 CLOCK_BOOTTIME 纳秒；不是截止值或授权。

    普通知识外路径不调用此函数，离线单元测试可向组合根显式注入同形状时钟。
    """
    if not hasattr(time, "CLOCK_BOOTTIME"):
        raise RuntimeError("knowledge_boottime_clock_unavailable")
    boot = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    return datetime.now(UTC), boot
