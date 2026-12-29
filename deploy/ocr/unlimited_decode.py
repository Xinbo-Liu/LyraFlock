"""Unlimited-OCR-2 原生单图解码的块汇总复用；不改变路由、精度或生成参数。"""

import math
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any


def _block_summaries(router: Any, keys: Any, blocks: int, clamp: float) -> tuple[Any, Any]:
    """保留固定原生 head_cls 路径的运算顺序、填充和精度，包括尚未填满的末块。"""
    from torch import bool as boolean
    from torch import exp, finfo, nan_to_num, where, zeros_like
    from torch.nn.functional import pad

    batch, length, dimension = keys.shape
    padded_length = blocks * router.block_size
    if padded_length > length:
        padded = pad(keys, (0, 0, 0, padded_length - length))
        real = pad(keys.new_ones(batch, length, dtype=boolean),
                   (0, padded_length - length), value=False)
    else:
        padded = keys[:, :padded_length]
        real = keys.new_ones(batch, padded_length, dtype=boolean)
    padded = padded.view(batch, blocks, router.block_size, dimension)
    valid = real.view(batch, blocks, router.block_size)
    head = router.head_cls.to(padded.dtype).view(1, 1, 1, dimension)
    weights = ((padded * head).sum(-1) * (1.0 / math.sqrt(dimension))).clamp(-clamp, clamp)
    negative = finfo(weights.dtype).min
    maximum = where(valid, weights, weights.new_full((), negative)).amax(dim=-1, keepdim=True)
    maximum = where(valid.any(dim=-1, keepdim=True), maximum, zeros_like(maximum))
    exponentials = exp(weights - maximum) * valid.to(weights.dtype)
    normalized = exponentials / exponentials.sum(dim=-1, keepdim=True).clamp_min(1e-6)
    summaries = nan_to_num((normalized.unsqueeze(-1) * padded).sum(dim=2),
                           nan=0.0, posinf=0.0, neginf=0.0)
    return summaries, valid.any(dim=-1)


def _cached_scorer(original: Callable[..., Any], cache: dict[Any, tuple[int, Any, Any]],
                   clamp: float, score_negative: float) -> Callable[..., Any]:
    """为本图绑定原评分函数、数值常量及最小矩阵操作，不持有模型加载能力。"""
    from torch import arange, matmul

    def scores(router: Any, queries: Any, keys: Any, positions: Any, blocks: int) -> Any:
        """预填充和其他路由仍走原函数；缓存只适用于单序列逐 token 追加的 head_cls 解码。"""
        if router.stage0 != "head_cls" or queries.shape[:2] != (1, 1) or router.local_blocks < 1:
            return original(router, queries, keys, positions, blocks)
        entry = cache.get(router)
        if entry is None or entry[0] != blocks:
            summaries, valid = _block_summaries(router, keys, blocks, clamp)
            cache[router] = blocks, summaries, valid
        else:
            _, summaries, valid = entry
        # 原生 infer 只追加 KV。同一块内，仅末块仍在变化，而 local_blocks >= 1 保证它不参与远端路由。
        # 跨块时重建汇总，使刚完成的末块在未来可见前更新；不能把此缓存带到下一张图。
        values = matmul(queries, summaries.transpose(-1, -2)) * (1.0 / math.sqrt(keys.shape[-1]))
        values = values.clamp(-clamp, clamp)
        block_ids = arange(blocks, device=keys.device)
        keep = ((block_ids[None, None, :] <= positions[:, :, None] // router.block_size - router.local_blocks)
                & valid[:, None, :])
        return values.masked_fill(~keep, score_negative)

    return scores


@contextmanager
def cache_decode_block_summaries(module: Any) -> Iterator[None]:
    """接收启动时已核对的解码模块；单图结束或异常均恢复原函数并释放缓存。"""
    original = module._block_scores_infer
    cache: dict[Any, tuple[int, Any, Any]] = {}
    module._block_scores_infer = _cached_scorer(original, cache, module._ACT_CLAMP, module._SCORE_NEG)
    try:
        yield
    finally:
        module._block_scores_infer = original
        cache.clear()
