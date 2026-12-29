"""读取候选锁字节并建立无重复键的稳定内存对象。

本模块只负责输入身份和 JSON 解码，不解释任何候选策略或批准值。
"""

from __future__ import annotations

from typing import Any

from scripts.docs.knowledge_base.schema.primitives import decode_json_object


def load_candidate_lock(payload: bytes) -> dict[str, Any]:
    """把候选锁原始字节严格解码为对象，重复键与 BOM 立即失败。

    参数:
        payload（bytes）表示从稳定版本快照取得的候选锁原始字节。

    返回:
        dict[str, Any]: 保持输入成员顺序且确认无重复键的候选锁对象。
    """

    return decode_json_object(payload, label="candidate-lock.json")
