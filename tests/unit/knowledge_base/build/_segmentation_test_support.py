"""正文、表格分段与预览共用词级和字符级输入；不替换被测边界规划算法。"""
from dataclasses import replace
from typing import cast

from agent_contracts.knowledge.table import TABLE_ROW_SCHEMA_V1, table_row_bytes_v1
from knowledge_base.application.build.evidence_segmentation import (
    CanonicalSafeBoundaryPolicyV1,
    FixedProseSegmentationV1,
)
from knowledge_base.domain.foundation.content import TokenizerEncodingV1, TokenizerIdentityV1, TokenizerTokenV1

_TOKENIZER_IDENTITY = TokenizerIdentityV1(
    component_id="fixture-tokenizer-1",
    repository="fixture/tokenizer",
    revision="a" * 40,
)


class _WordTokenizer:
    """按空白词数计数并暴露可替换身份的测试 tokenizer。"""

    def __init__(
        self,
        *,
        identity: TokenizerIdentityV1 = _TOKENIZER_IDENTITY,
        invalid_count: int | bool | None = None,
    ) -> None:
        """注入稳定身份和可选负向返回值，正常路径不改变被测分段参数。"""
        self._identity = identity
        self._invalid_count = invalid_count

    @property
    def identity(self) -> TokenizerIdentityV1:
        """返回测试绑定的文件身份。"""

        return self._identity

    def count_tokens(self, text: str) -> int:
        """正常时以空白词数模拟无截断 tokenizer。"""

        if self._invalid_count is not None:
            return self._invalid_count
        return len(text.split())

    def encode(self, text: str) -> TokenizerEncodingV1:
        """返回与测试词序一致且完整覆盖空格的令牌 ID 和 scalar offset。"""

        if self._invalid_count is not None:
            # 负向类型测试：故意返回非编码对象以验证计数结果的运行时拒绝。
            return cast(TokenizerEncodingV1, self._invalid_count)
        words = text.split()
        tokens: list[TokenizerTokenV1] = []
        cursor = 0
        for index, word in enumerate(words):
            start = text.index(word, cursor)
            word_end = start + len(word)
            end = len(text) if index == len(words) - 1 else word_end + 1
            tokens.append(
                TokenizerTokenV1(
                    token_id=int(word.removeprefix("w")),
                    start_scalar=start,
                    end_scalar=end,
                )
            )
            cursor = end
        return TokenizerEncodingV1(
            input_scalar_count=len(text),
            tokens=tuple(tokens),
        )


def _word_fixture(word_count: int = 600) -> tuple[str, tuple[int, ...]]:
    """返回正文以及每个词在 Python 字符串中的起点。"""

    words = [f"w{index}" for index in range(word_count)]
    starts: list[int] = []
    offset = 0
    for word in words:
        starts.append(offset)
        offset += len(word) + 1
    return " ".join(words), tuple(starts)


_SCALAR_TOKENIZER_IDENTITY = TokenizerIdentityV1("segment-test", "tests/segment", "a" * 40)


class _ScalarTokenizer:
    """保留真实领域编码，只在指定的独立分段编码中注入等数量的身份漂移。"""

    identity = _SCALAR_TOKENIZER_IDENTITY

    def __init__(self, *, fault: str = "none", fail_on_segment: int = 0, multiplicity: int = 1) -> None:
        """每次服务调用的首份编码是全文，后续编码是实际分段；不替换被测实现。"""
        self.fault = fault
        self.fail_on_segment = fail_on_segment
        self.multiplicity = multiplicity
        self.calls: list[str] = []

    def encode(self, text: str) -> TokenizerEncodingV1:
        """同一码点可以产生多个相邻 token，全部结果仍通过完整领域构造器。"""
        tokens = tuple(
            TokenizerTokenV1(ord(character), index, index + 1)
            for index, character in enumerate(text)
            for _ in range(self.multiplicity)
        )
        segment_index = len(self.calls) - 1
        self.calls.append(text)
        if segment_index == self.fail_on_segment:
            if self.fault == "changed":
                tokens = (replace(tokens[0], token_id=0), *tokens[1:])
            elif self.fault == "reordered":
                # 只交换 ID，原 scalar offsets、token 数量和全文摘要输入均不变。
                tokens = (
                    replace(tokens[0], token_id=tokens[1].token_id),
                    replace(tokens[1], token_id=tokens[0].token_id),
                    *tokens[2:],
                )
            elif self.fault == "repeated":
                tokens = tuple(replace(token, token_id=0) for token in tokens)
        return TokenizerEncodingV1(len(text), tokens)

    def count_tokens(self, text: str) -> int:
        """仅供端口一致性；被测服务仍逐次取得真实编码而非只问计数。"""
        return len(text) * self.multiplicity


def _table_row(ordinal: int, text: str) -> str:
    """以实际规范编码器形成可回读的完整原生行，不手工拼接压缩字段。"""
    return table_row_bytes_v1({
        "schema": TABLE_ROW_SCHEMA_V1,
        "source_digest": "sha256:" + "1" * 64,
        "sheet": "核验𠀋",
        "sheet_ordinal": 1,
        "row_start": ordinal,
        "row_end": ordinal,
        "column_start": 1,
        "column_end": 1,
        "headers": [],
        "cells": [[f"A{ordinal}", text, None, "builtin:0", False, 1, 1]],
    }).decode("utf-8")


def _scalar_segmentation(tokenizer: _ScalarTokenizer) -> FixedProseSegmentationV1:
    """使用真实服务与规划器，不引入通过标记或备用执行路径。"""
    return FixedProseSegmentationV1(
        tokenizer=tokenizer,
        tokenizer_identity=_SCALAR_TOKENIZER_IDENTITY,
        boundary_policy=CanonicalSafeBoundaryPolicyV1(),
    )
