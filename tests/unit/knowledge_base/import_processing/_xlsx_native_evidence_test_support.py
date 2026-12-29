"""共享逐标量编码的确定性分词器替身。"""

from __future__ import annotations

from knowledge_base.domain.foundation.content import TokenizerEncodingV1, TokenizerIdentityV1, TokenizerTokenV1


class _ScalarTokenizer:
    """每标量一令牌，只用于证明完整 JSON 行边界而非模拟真实模型性能。"""

    identity = TokenizerIdentityV1("qwen3-embedding-0.6b", "Qwen/Qwen3-Embedding-0.6B", "a" * 40)

    def encode(self, text: str) -> TokenizerEncodingV1:
        """令牌 ID 与原 scalar 相同，使子串核验能发现任何截断。"""
        return TokenizerEncodingV1(
            len(text), tuple(TokenizerTokenV1(ord(value), i, i + 1) for i, value in enumerate(text))
        )

    def count_tokens(self, text: str) -> int:
        """计数与测试编码保持完全一致。"""
        return len(text)
