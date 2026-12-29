"""部署控制面共享的规范 JSON 与有界连续后缀原语。"""

from __future__ import annotations

from collections.abc import Sequence

from agent_contracts.foundation.strict_json import dumps_canonical_json


def canonical_json_bytes(value: object) -> bytes:
    """把控制面对象序列化为稳定 UTF-8 规范 JSON。

    参数:
        value（object）表示仅包含 JSON 可编码类型的计划、日志或证据对象。

    返回:
        bytes: 键排序、无多余空白且拒绝非有限数值的 UTF-8 JSON。
    """

    return dumps_canonical_json(value).encode("utf-8")


def newest_json_suffix_lengths(
    values: Sequence[object],
    *,
    maximum_bytes: Sequence[int],
) -> tuple[int, ...]:
    """单次编码每个候选，计算多个 JSON 数组预算可容纳的最新连续后缀长度。

    参数:
        values（Sequence[object]）表示按时间从旧到新排列的 JSON 兼容对象。
        maximum_bytes（Sequence[int]）表示一个或多个完整 JSON 数组的严格字节上限。

    返回:
        tuple[int, ...]: 与预算顺序一致的连续后缀长度；较小预算失败后不会跳过新事件再接纳旧事件。

    异常:
        ValueError: 预算集合为空，或任一预算无法至少容纳空数组时抛出。
    """

    budgets = tuple(maximum_bytes)
    if not budgets or any(type(budget) is not int or budget < 2 for budget in budgets):
        raise ValueError("JSON 数组字节上限必须至少容纳空数组")
    selected_lengths = [0] * len(budgets)
    encoded_sizes = [2] * len(budgets)  # []
    accepting = [True] * len(budgets)
    for value in reversed(values):
        item_size = len(canonical_json_bytes(value))
        for index, budget in enumerate(budgets):
            if not accepting[index]:
                continue
            additional = item_size + int(selected_lengths[index] > 0)
            if encoded_sizes[index] + additional > budget:
                accepting[index] = False
                continue
            selected_lengths[index] += 1
            encoded_sizes[index] += additional
        if not any(accepting):
            break
    return tuple(selected_lengths)


def newest_json_items_within(
    values: Sequence[object],
    *,
    maximum_bytes: int,
) -> list[object]:
    """在线性时间内保留不超过规范 JSON 数组上限的最新连续后缀。

    参数:
        values（Sequence[object]）表示按时间从旧到新排列的 JSON 兼容对象。
        maximum_bytes（int）表示包含方括号和分隔符在内的完整 JSON 数组严格字节上限。

    返回:
        list[object]: 保持原顺序且能够完整编码的最新连续对象；最新对象本身超限时返回空列表。
    """

    (selected_length,) = newest_json_suffix_lengths(
        values,
        maximum_bytes=(maximum_bytes,),
    )
    if selected_length == 0:
        return []
    return list(values[-selected_length:])


__all__ = [
    "canonical_json_bytes",
    "newest_json_items_within",
    "newest_json_suffix_lengths",
]
