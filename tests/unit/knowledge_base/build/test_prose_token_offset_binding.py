"""独立分段复核必须绑定完整 token offsets，重复 ID 不能替代原文位置。"""

from __future__ import annotations

from collections import Counter
from dataclasses import replace

import pytest

from knowledge_base.application.build.evidence_segmentation import (
    CanonicalSafeBoundaryPolicyV1,
    FixedProseSegmentationV1,
    FixedSegmentationUnverifiable,
)
from knowledge_base.domain.foundation.content import (
    CANONICAL_SAFE_BOUNDARY_POLICY_ID_V1,
    FixedProseSegmentV1,
    ProseSegmentRangeV1,
    TokenizerEncodingV1,
    TokenizerIdentityV1,
    TokenizerTokenV1,
)
from knowledge_base.ports.content import TokenizerPort

_IDENTITY = TokenizerIdentityV1("unit-tokenizer", "unit/tokenizer", "a" * 40)


class _Tokenizer:
    """合成实际编码值；不冒充生产 tokenizer，只注入相同 ID 对应的错误原文位置。"""

    def __init__(
        self, full_text: str, *, distortion: str | None = None, distort_after: int = 0, multiplicity: int = 1,
    ) -> None:
        """完整编码与独立片段编码均保留真实范围；指定的全文调用才注入边界反例。"""
        self.full_text = full_text
        self.distortion = distortion
        self.distort_after = distort_after
        self.multiplicity = multiplicity
        self.full_encodings: list[TokenizerEncodingV1] = []
        self.identity_reads = 0

    @property
    def identity(self) -> TokenizerIdentityV1:
        """记录调用前后仍独立核验身份，不使用跨调用通过缓存。"""
        self.identity_reads += 1
        return _IDENTITY

    def encode(self, text: str) -> TokenizerEncodingV1:
        """同一 scalar 可有多个 byte-fallback token，所有值仍经过真实领域构造校验。"""
        tokens = [
            TokenizerTokenV1(ord(character), index, index + 1)
            for index, character in enumerate(text)
            for _ in range(self.multiplicity)
        ]
        if text == self.full_text and len(self.full_encodings) >= self.distort_after and self.distortion is not None:
            assert self.multiplicity == 1
            boundary = 320 if self.distortion.endswith("start") else 384
            tokens[boundary - 1] = replace(tokens[boundary - 1], end_scalar=boundary + 1)
            if self.distortion.startswith("shifted"):
                tokens[boundary] = replace(tokens[boundary], start_scalar=boundary + 1, end_scalar=boundary + 2)
        result = TokenizerEncodingV1(len(text), tuple(tokens))
        if text == self.full_text:
            self.full_encodings.append(result)
        return result

    def count_tokens(self, text: str) -> int:
        """完整计数，不在测试中替代被测分段算法。"""
        return len(self.encode(text).tokens)


class _FixedPolicy:
    """返回指定有序区间且声明正确 ID，证明身份声明不等于边界已经安全。"""

    policy_id = CANONICAL_SAFE_BOUNDARY_POLICY_ID_V1

    def __init__(self, ranges: tuple[ProseSegmentRangeV1, ...]) -> None:
        """冻结本用例的唯一边界反例。"""
        self.ranges = ranges

    def plan_prose(
        self, *, text: str, tokenizer: TokenizerPort, target_tokens: int, maximum_tokens: int, overlap_tokens: int,
    ) -> tuple[ProseSegmentRangeV1, ...]:
        """只交付区间，不修改 tokenizer 或复核方法。"""
        assert (target_tokens, maximum_tokens, overlap_tokens) == (384, 512, 64)
        return self.ranges


def _segmenter(
    tokenizer: _Tokenizer, policy: CanonicalSafeBoundaryPolicyV1 | _FixedPolicy | None = None,
) -> FixedProseSegmentationV1:
    """实际生产入口完整运行，只有外部 tokenizer/规划端口由本用例提供。"""
    return FixedProseSegmentationV1(
        tokenizer=tokenizer, tokenizer_identity=_IDENTITY,
        boundary_policy=CanonicalSafeBoundaryPolicyV1() if policy is None else policy,
    )


def _assert_exact_segments(text: str, segments: tuple[FixedProseSegmentV1, ...]) -> None:
    """独立核对三种位置与原文切片，不把 token 数当成字符数或 UTF-8 字节数。"""
    assert segments and segments[0].start_scalar == 0 and segments[-1].end_scalar == len(text)
    for segment in segments:
        assert segment.text == text[segment.start_scalar:segment.end_scalar]
        assert segment.start_byte == len(text[:segment.start_scalar].encode("utf-8"))
        assert segment.end_byte_exclusive == len(text[:segment.end_scalar].encode("utf-8"))
        assert segment.token_count == segment.end_token_exclusive - segment.start_token
        assert segment.end_scalar - segment.start_scalar == len(segment.text)


@pytest.mark.parametrize("character", ("a", "中", "𠀋", "é"))
@pytest.mark.parametrize("distortion", ("overlap_end", "overlap_start", "shifted_end", "shifted_start"))
def test_equal_token_ids_do_not_authorize_a_different_scalar_boundary(character: str, distortion: str) -> None:
    """完整编码合法且 ID/数量相同，仍拒绝非安全切点或对应到另一 scalar 的端点。"""
    text = character * 700
    tokenizer = _Tokenizer(text, distortion=distortion)
    policy = _FixedPolicy((ProseSegmentRangeV1(0, 384), ProseSegmentRangeV1(320, 700)))
    with pytest.raises(FixedSegmentationUnverifiable, match="^canonical_boundary_token_offset_mismatch$"):
        _segmenter(tokenizer, policy).segment_prose(canonical_text=text)


@pytest.mark.parametrize("distortion", ("overlap_end", "overlap_start", "shifted_end", "shifted_start"))
def test_verifier_rechecks_offsets_when_encoding_changes_after_real_planning(distortion: str) -> None:
    """真实规划器先给出安全区间，第二次编码漂移仍不能借同 ID/同组件声明通过。"""
    text = "a" * 700
    tokenizer = _Tokenizer(text, distortion=distortion, distort_after=1)
    with pytest.raises(FixedSegmentationUnverifiable, match="^canonical_boundary_token_offset_mismatch$"):
        _segmenter(tokenizer).segment_prose(canonical_text=text)
    assert len(tokenizer.full_encodings) == 2


@pytest.mark.parametrize("distortion", ("overlap_end", "overlap_start"))
def test_real_policy_can_avoid_internal_overlaps_without_rejecting_the_document(distortion: str) -> None:
    """内部重叠本身不是故障；规划和独立复核都选择完整编码中的实际安全端点。"""
    text = "a" * 700
    tokenizer = _Tokenizer(text, distortion=distortion)
    segments = _segmenter(tokenizer).segment_prose(canonical_text=text)
    _assert_exact_segments(text, segments)
    assert len(segments) == 2
    assert segments[0].end_token_exclusive - segments[1].start_token == 64
    assert tokenizer.identity_reads == 2


@pytest.mark.parametrize("character", ("a", "中", "𠀋", "é"))
@pytest.mark.parametrize("multiplicity", (1, 2, 4))
@pytest.mark.parametrize("length", (1, 128, 512, 700, 1025))
def test_valid_unicode_and_byte_fallback_boundaries_preserve_exact_output(
    character: str, multiplicity: int, length: int,
) -> None:
    """重复 ID、多 token 共占一码点和多字节字符都沿同一验证路径保持有效。"""
    text = character * length
    tokenizer = _Tokenizer(text, multiplicity=multiplicity)
    segments = _segmenter(tokenizer).segment_prose(canonical_text=text)
    _assert_exact_segments(text, segments)
    assert all(segment.token_count == len(segment.text) * multiplicity for segment in segments)
    assert all(segment.token_count <= 512 for segment in segments)
    for previous, current in zip(segments, segments[1:], strict=False):
        assert previous.end_token_exclusive - current.start_token == 64
        assert (previous.end_scalar - current.start_scalar) * multiplicity == 64
    assert tokenizer.identity_reads == 2


@pytest.mark.parametrize("length", (1024, 8192, 32768))
def test_full_token_identity_is_projected_once_per_validation_not_once_per_segment(
    monkeypatch: pytest.MonkeyPatch, length: int,
) -> None:
    """只统计真实 property 访问次数，不使用计时阈值或替换其生成的 token ID。"""
    descriptor = vars(TokenizerEncodingV1)["token_ids"]
    assert isinstance(descriptor, property)
    original = descriptor.fget
    assert original is not None
    projections: Counter[int] = Counter()

    def observed(encoding: TokenizerEncodingV1) -> tuple[int, ...]:
        """返回原 getter 的真实值，以对象身份区分完整编码和局部编码。"""
        if encoding.input_scalar_count == length:
            projections[id(encoding)] += 1
        values: object = original(encoding)
        assert isinstance(values, tuple) and all(type(value) is int for value in values)
        return values

    monkeypatch.setattr(TokenizerEncodingV1, "token_ids", property(observed))
    text = "a" * length
    tokenizer = _Tokenizer(text)
    segmenter = _segmenter(tokenizer)
    first = segmenter.segment_prose(canonical_text=text)
    assert len(first) > 1 and len(tokenizer.full_encodings) == 2
    assert projections[id(tokenizer.full_encodings[0])] == 0
    assert projections[id(tokenizer.full_encodings[1])] == 1
    second = segmenter.segment_prose(canonical_text=text)
    assert second == first and len(tokenizer.full_encodings) == 4
    assert projections[id(tokenizer.full_encodings[2])] == 0
    assert projections[id(tokenizer.full_encodings[3])] == 1
    assert tokenizer.identity_reads == 4


class _WrongIdTokenizer(_Tokenizer):
    """原文 offset 不变但局部 token ID 变化，用于保护独立 ID 校验。"""

    def encode(self, text: str) -> TokenizerEncodingV1:
        """只对片段改变一个 ID，不修改正文或偏移。"""
        result = super().encode(text)
        if text != self.full_text:
            result = replace(result, tokens=(replace(result.tokens[0], token_id=0), *result.tokens[1:]))
        return result


def test_matching_offsets_do_not_replace_existing_token_id_validation() -> None:
    """位置一致不能替代 token ID 连续子序列校验。"""
    text = "a" * 700
    with pytest.raises(FixedSegmentationUnverifiable, match="^canonical_boundary_token_subsequence_mismatch$"):
        _segmenter(_WrongIdTokenizer(text)).segment_prose(canonical_text=text)


@pytest.mark.parametrize("second_start", (319, 321))
def test_original_exact_overlap_requirement_is_preserved(second_start: int) -> None:
    """字符端点合法且 ID 相同仍必须满足精确 64-token 重叠，不接受近似值。"""
    text = "a" * 700
    policy = _FixedPolicy((ProseSegmentRangeV1(0, 384), ProseSegmentRangeV1(second_start, 700)))
    with pytest.raises(FixedSegmentationUnverifiable, match="^canonical_boundary_overlap_mismatch$"):
        _segmenter(_Tokenizer(text), policy).segment_prose(canonical_text=text)
