"""用锁定 tokenizer 核验检索证据的正文分段边界。"""

from __future__ import annotations

from dataclasses import asdict
from typing import Literal

from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.table import table_row_scalar_ranges_v1
from knowledge_base.domain.analysis.table_rows import table_fragment_retrieval_texts_v1
from knowledge_base.domain.foundation.content import (
    CANONICAL_SAFE_BOUNDARY_POLICY_ID_V1,
    FIXED_PROSE_MAXIMUM_TOKENS_V1,
    FIXED_PROSE_OVERLAP_TOKENS_V1,
    FIXED_PROSE_TARGET_TOKENS_V1,
    FixedProseSegmentV1,
    NonRetrievableStructureSegmentV1,
    ProseSegmentRangeV1,
    TableFragmentSegmentV1,
    TokenizerEncodingV1,
    TokenizerIdentityV1,
)
from knowledge_base.ports.content import (
    CanonicalSafeBoundaryPolicyPort,
    TokenizerPort,
)

__all__ = [
    "CanonicalSafeBoundaryPolicyV1",
    "FixedProseSegmentationV1",
    "FixedSegmentationUnverifiable",
]


class FixedSegmentationUnverifiable(RuntimeError):
    """tokenizer、边界实现或返回范围无法证明满足机器锁。"""


def _capacity(tokenizer: TokenizerPort) -> int:
    """采用实例实际可承载的正文长度，同时保留知识格式的硬上限。"""
    limit = getattr(tokenizer, "prose_capacity", FIXED_PROSE_MAXIMUM_TOKENS_V1)
    if type(limit) is not int or not FIXED_PROSE_TARGET_TOKENS_V1 <= limit <= FIXED_PROSE_MAXIMUM_TOKENS_V1:
        raise FixedSegmentationUnverifiable("canonical_token_capacity_invalid")
    return limit


class CanonicalSafeBoundaryPolicyV1:
    """只在完整 tokenizer offset 可证明的 scalar 边界确定正文范围。

    每个材料已经由资料处理阶段限定在同一结构父节点。本策略不解释标点或标签，
    只把相邻 token offset 首尾相接的位置视为安全边界；这同时避免拆开 byte
    fallback 为同一 scalar 产生的多个令牌。非末段选择最接近 384 token 且不
    超过 512 token 的唯一候选，并提前证明下一段回退 64 token 后仍在安全边界。
    """

    @property
    def policy_id(self) -> str:
        """返回候选真源登记的唯一边界策略身份。

        返回:
            str: 候选合同锁定的安全边界策略标识。
        """

        return CANONICAL_SAFE_BOUNDARY_POLICY_ID_V1

    def plan_prose(
        self,
        *,
        text: str,
        tokenizer: TokenizerPort,
        target_tokens: int,
        maximum_tokens: int,
        overlap_tokens: int,
    ) -> tuple[ProseSegmentRangeV1, ...]:
        """按 token offset 安全边界、固定目标和精确重叠返回完整有序范围。

        参数:
            text（str）表示待规划且不得被改写的规范正文。
            tokenizer（TokenizerPort）表示提供完整 token offset 的锁定分词端口。
            target_tokens（int）表示候选合同要求的优选段长。
            maximum_tokens（int）表示任一正文段允许包含的 token 上限。
            overlap_tokens（int）表示相邻正文段必须复用的 token 数量。

        返回:
            tuple[ProseSegmentRangeV1, ...]: 覆盖完整正文且满足安全边界与固定重叠的有序范围。
        """

        if (
            target_tokens != FIXED_PROSE_TARGET_TOKENS_V1
            or maximum_tokens != _capacity(tokenizer)
            or overlap_tokens != FIXED_PROSE_OVERLAP_TOKENS_V1
        ):
            raise FixedSegmentationUnverifiable("canonical_boundary_parameters_changed")
        if not isinstance(text, str) or not text:
            raise FixedSegmentationUnverifiable("canonical_prose_empty_or_invalid")
        try:
            encoding = tokenizer.encode(text)
        except Exception as error:
            raise FixedSegmentationUnverifiable("canonical_boundary_tokenizer_failed") from error
        if not isinstance(encoding, TokenizerEncodingV1) or encoding.input_scalar_count != len(text):
            raise FixedSegmentationUnverifiable("canonical_boundary_tokenizer_result_invalid")

        safe_boundaries = _safe_token_boundaries(encoding)
        total_tokens = len(encoding.tokens)
        start_token = 0
        ranges: list[ProseSegmentRangeV1] = []
        while total_tokens - start_token > maximum_tokens:
            upper_bound = min(start_token + maximum_tokens, total_tokens - 1)
            candidates = (
                end_token
                for end_token in range(start_token + overlap_tokens + 1, upper_bound + 1)
                if end_token in safe_boundaries and end_token - overlap_tokens in safe_boundaries
            )
            try:
                end_token = min(
                    candidates,
                    key=lambda candidate: (
                        abs((candidate - start_token) - target_tokens),
                        candidate,
                    ),
                )
            except ValueError as error:
                raise FixedSegmentationUnverifiable("canonical_safe_boundary_unavailable") from error
            ranges.append(
                ProseSegmentRangeV1(
                    start_scalar=safe_boundaries[start_token],
                    end_scalar=safe_boundaries[end_token],
                )
            )
            start_token = end_token - overlap_tokens

        ranges.append(
            ProseSegmentRangeV1(
                start_scalar=safe_boundaries[start_token],
                end_scalar=safe_boundaries[total_tokens],
            )
        )
        return tuple(ranges)


class FixedProseSegmentationV1:
    """按机器锁登记参数切分正文，并独立核对边界结果。

    生产使用 ``CanonicalSafeBoundaryPolicyV1`` 给出边界；本类再独立核对
    tokenizer 完整身份、参数、范围覆盖、512 token 上限和 64 token 重叠，
    不信任策略只因返回了登记 ID 就一定实现正确。正文与表格共用同次完整编码的
    token 身份索引；格式分支只决定分段规划、重叠规则及超长结构分类，不另行解释 token 等价。
    """

    def __init__(
        self,
        *,
        tokenizer: TokenizerPort,
        tokenizer_identity: TokenizerIdentityV1,
        boundary_policy: CanonicalSafeBoundaryPolicyPort,
    ) -> None:
        """绑定唯一 tokenizer 与边界端口，实际调用时仍会重新读取身份。

        参数:
            tokenizer（TokenizerPort）表示执行正文编码的本地锁定分词端口。
            tokenizer_identity（TokenizerIdentityV1）表示构建开始前核验通过的分词器身份。
            boundary_policy（CanonicalSafeBoundaryPolicyPort）表示生成安全 scalar 边界的固定策略端口。
        """

        self._tokenizer = tokenizer
        if not isinstance(tokenizer_identity, TokenizerIdentityV1):
            raise TypeError("segmentation_tokenizer_identity_invalid")
        self._tokenizer_identity = tokenizer_identity
        self._boundary_policy = boundary_policy

    def segment_prose(self, *, canonical_text: str) -> tuple[FixedProseSegmentV1, ...]:
        """核验边界策略给出的完整正文分段，不修改、规范化或截断输入。

        参数:
            canonical_text（str）表示已经规范化且必须完整覆盖的正文。

        返回:
            tuple[FixedProseSegmentV1, ...]: 按正文顺序排列并带 token、scalar 与字节边界的固定分段。
        """

        if not isinstance(canonical_text, str) or not canonical_text:
            raise FixedSegmentationUnverifiable("canonical_prose_empty_or_invalid")
        self._require_runtime_identities()
        try:
            ranges = self._boundary_policy.plan_prose(
                text=canonical_text,
                tokenizer=self._tokenizer,
                target_tokens=FIXED_PROSE_TARGET_TOKENS_V1,
                maximum_tokens=_capacity(self._tokenizer),
                overlap_tokens=FIXED_PROSE_OVERLAP_TOKENS_V1,
            )
        except FixedSegmentationUnverifiable:
            raise
        except Exception as error:
            raise FixedSegmentationUnverifiable("canonical_boundary_planning_failed") from error
        result = self._validate_ranges(canonical_text=canonical_text, ranges=ranges)
        self._require_runtime_identities()
        return result

    def segment_table_cells(
        self, *, canonical_table_text: str
    ) -> tuple[FixedProseSegmentV1 | NonRetrievableStructureSegmentV1, ...]:
        """小行组保留完整结构；超长组建立有原位置的检索片段，原材料保持完整。

        参数:
            canonical_table_text（str）表示保留完整单元格关系的规范表格文本。

        返回:
            tuple[FixedProseSegmentV1 | NonRetrievableStructureSegmentV1, ...]: 完整组或需要回读上下文的片段；
            原生表格只索引主格文字，不为纯存储字段建立检索入口；超长组无可索引文字时返回不可检索记录。
        """

        if not isinstance(canonical_table_text, str) or not canonical_table_text:
            raise FixedSegmentationUnverifiable("canonical_table_empty_or_invalid")
        self._require_runtime_identities()
        encoding = self._encode(canonical_table_text)
        try:
            row_ranges = table_row_scalar_ranges_v1(canonical_table_text)
        except KnowledgeContractError as error:
            raise FixedSegmentationUnverifiable("table_row_groups_invalid") from error
        row_ranges = row_ranges or ((0, len(canonical_table_text)),)
        token_index = _TokenSliceIndexV1(encoding)
        offsets = _utf8_offsets(
            canonical_table_text, boundaries=frozenset(value for row_range in row_ranges for value in row_range)
        )
        result: list[FixedProseSegmentV1 | NonRetrievableStructureSegmentV1] = []
        groups: list[tuple[int, int, int, int, str, int]] = []
        for start, end in row_ranges:
            text = canonical_table_text[start:end]
            segment_encoding = self._encode(text)
            token_count = len(segment_encoding.tokens)
            start_token, end_token = token_index.token_at_scalar(start), token_index.token_at_scalar(end)
            if start_token is None or end_token is None or token_index.mismatch(
                segment_encoding, start_token=start_token, end_token=end_token,
                start_scalar=start, end_scalar=end,
            ) is not None:
                raise FixedSegmentationUnverifiable("table_row_group_token_boundary_unverifiable")
            groups.append((start, end, start_token, end_token, text, token_count))
        for start, end, start_token, end_token, text, token_count in groups:
            if token_count <= _capacity(self._tokenizer):
                result.append(FixedProseSegmentV1(len(result), start, end, start_token, end_token,
                                                  offsets[start], offsets[end], text, token_count))
                continue
            fragments = self.segment_prose(canonical_text=text)
            projections = table_fragment_retrieval_texts_v1(
                text, tuple((item.start_scalar, item.end_scalar) for item in fragments),
            )
            before = len(result)
            for fragment, retrieval_text in zip(fragments, projections, strict=True):
                if not retrieval_text.strip():
                    continue
                if len(self._encode(retrieval_text).tokens) > _capacity(self._tokenizer):
                    raise FixedSegmentationUnverifiable("table_fragment_retrieval_token_limit_exceeded")
                fields = asdict(fragment) | {
                    "ordinal": len(result), "start_scalar": start + fragment.start_scalar,
                    "end_scalar": start + fragment.end_scalar, "start_token": start_token + fragment.start_token,
                    "end_token_exclusive": start_token + fragment.end_token_exclusive,
                    "start_byte": offsets[start] + fragment.start_byte,
                    "end_byte_exclusive": offsets[start] + fragment.end_byte_exclusive,
                }
                result.append(TableFragmentSegmentV1(**fields, retrieval_text=retrieval_text))
            if len(result) == before:
                result.append(NonRetrievableStructureSegmentV1(len(result), start, end, start_token, end_token,
                                                               offsets[start], offsets[end], text, token_count))
        self._require_runtime_identities()
        return tuple(result)

    def _require_runtime_identities(self) -> None:
        """要求端口当前身份与候选注入文件集合和边界策略 ID 精确一致。"""

        try:
            tokenizer_identity = self._tokenizer.identity
            boundary_policy_id = self._boundary_policy.policy_id
        except Exception as error:
            raise FixedSegmentationUnverifiable("segmentation_runtime_identity_unavailable") from error
        if tokenizer_identity != self._tokenizer_identity:
            raise FixedSegmentationUnverifiable("tokenizer_identity_mismatch")
        if boundary_policy_id != CANONICAL_SAFE_BOUNDARY_POLICY_ID_V1:
            raise FixedSegmentationUnverifiable("boundary_policy_identity_mismatch")

    def _validate_ranges(
        self,
        *,
        canonical_text: str,
        ranges: tuple[ProseSegmentRangeV1, ...],
    ) -> tuple[FixedProseSegmentV1, ...]:
        """按完整编码独立核 ID、安全字符端点与精确重叠，拒绝缺口、倒退、越界和自动截断。"""

        if type(ranges) is not tuple or not ranges:
            raise FixedSegmentationUnverifiable("canonical_boundary_ranges_invalid")
        if any(not isinstance(item, ProseSegmentRangeV1) for item in ranges):
            raise FixedSegmentationUnverifiable("canonical_boundary_range_type_invalid")
        if ranges[0].start_scalar != 0 or ranges[-1].end_scalar != len(canonical_text):
            raise FixedSegmentationUnverifiable("canonical_boundary_coverage_incomplete")

        full_encoding = self._encode(canonical_text)
        token_index = _TokenSliceIndexV1(full_encoding)
        byte_offsets = _utf8_offsets(
            canonical_text,
            boundaries=frozenset(boundary for item in ranges for boundary in (item.start_scalar, item.end_scalar)),
        )
        segments: list[FixedProseSegmentV1] = []
        previous: ProseSegmentRangeV1 | None = None
        previous_end_token = 0
        for ordinal, item in enumerate(ranges):
            if item.end_scalar > len(canonical_text):
                raise FixedSegmentationUnverifiable("canonical_boundary_range_out_of_bounds")
            if previous is not None:
                if (
                    item.start_scalar <= previous.start_scalar
                    or item.end_scalar <= previous.end_scalar
                    or item.start_scalar >= previous.end_scalar
                ):
                    raise FixedSegmentationUnverifiable("canonical_boundary_progression_invalid")
                overlap_text = canonical_text[item.start_scalar : previous.end_scalar]
                if len(self._encode(overlap_text).tokens) != FIXED_PROSE_OVERLAP_TOKENS_V1:
                    raise FixedSegmentationUnverifiable("canonical_boundary_overlap_mismatch")

            segment_text = canonical_text[item.start_scalar : item.end_scalar]
            segment_encoding = self._encode(segment_text)
            token_count = len(segment_encoding.tokens)
            if token_count > _capacity(self._tokenizer):
                raise FixedSegmentationUnverifiable("canonical_segment_token_limit_exceeded")
            start_token = 0 if previous is None else previous_end_token - FIXED_PROSE_OVERLAP_TOKENS_V1
            end_token_exclusive = start_token + token_count
            mismatch = token_index.mismatch(
                segment_encoding, start_token=start_token, end_token=end_token_exclusive,
                start_scalar=item.start_scalar, end_scalar=item.end_scalar,
            )
            if mismatch is not None:
                raise FixedSegmentationUnverifiable(f"canonical_boundary_token_{mismatch}_mismatch")
            segments.append(
                FixedProseSegmentV1(
                    ordinal=ordinal,
                    start_scalar=item.start_scalar,
                    end_scalar=item.end_scalar,
                    start_token=start_token,
                    end_token_exclusive=end_token_exclusive,
                    start_byte=byte_offsets[item.start_scalar],
                    end_byte_exclusive=byte_offsets[item.end_scalar],
                    text=segment_text,
                    token_count=token_count,
                )
            )
            previous = item
            previous_end_token = end_token_exclusive
        if previous_end_token != len(full_encoding.tokens):
            raise FixedSegmentationUnverifiable("canonical_boundary_token_coverage_incomplete")
        return tuple(segments)

    def _encode(self, text: str) -> TokenizerEncodingV1:
        """经唯一 tokenizer 端口编码，并拒绝类型、长度或输入绑定值不一致。"""

        try:
            encoding = self._tokenizer.encode(text)
        except Exception as error:
            raise FixedSegmentationUnverifiable("tokenizer_encode_failed") from error
        if not isinstance(encoding, TokenizerEncodingV1):
            raise FixedSegmentationUnverifiable("tokenizer_encoding_invalid")
        if encoding.input_scalar_count != len(text):
            raise FixedSegmentationUnverifiable("tokenizer_encoding_input_mismatch")
        return encoding


class _TokenSliceIndexV1:
    """本次完整编码的唯一身份索引；不选择格式、不调用 tokenizer，也不缓存跨调用结论。"""

    def __init__(self, encoding: TokenizerEncodingV1) -> None:
        """一次投影全文 ID 与安全端点，两种查询方向均从同份完整编码派生。"""
        self._token_ids = encoding.token_ids
        self._safe_boundaries = _safe_token_boundaries(encoding)
        self._tokens_by_scalar = {scalar: token for token, scalar in self._safe_boundaries.items()}

    def token_at_scalar(self, scalar: int) -> int | None:
        """只返回原编码中真实存在的安全切点，不能用邻近 token 或数量猜测位置。"""
        return self._tokens_by_scalar.get(scalar)

    def mismatch(
        self, segment: TokenizerEncodingV1, *, start_token: int, end_token: int,
        start_scalar: int, end_scalar: int,
    ) -> Literal["subsequence", "offset"] | None:
        """共用顺序核 token 范围、数量、完整 ID 子序列和原文端点，格式入口只映射错误分类。"""
        if (
            not 0 <= start_token < end_token <= len(self._token_ids)
            or end_token - start_token != len(segment.tokens)
            or self._token_ids[start_token:end_token] != segment.token_ids
        ):
            return "subsequence"
        if (
            self._safe_boundaries.get(start_token) != start_scalar
            or self._safe_boundaries.get(end_token) != end_scalar
        ):
            return "offset"
        return None


def _utf8_offsets(text: str, *, boundaries: frozenset[int]) -> dict[int, int]:
    """单次扫描形成所需 scalar 边界的精确 UTF-8 字节偏移。"""

    if not boundaries or min(boundaries) < 0 or max(boundaries) > len(text):
        raise FixedSegmentationUnverifiable("canonical_boundary_range_out_of_bounds")
    result: dict[int, int] = {}
    byte_offset = 0
    for scalar_offset, character in enumerate(text):
        if scalar_offset in boundaries:
            result[scalar_offset] = byte_offset
        byte_offset += len(character.encode("utf-8", errors="strict"))
    if len(text) in boundaries:
        result[len(text)] = byte_offset
    if result.keys() != boundaries:
        raise FixedSegmentationUnverifiable("canonical_boundary_utf8_offset_unavailable")
    return result


def _safe_token_boundaries(encoding: TokenizerEncodingV1) -> dict[int, int]:
    """返回 token 序号到 scalar offset 的安全边界，跳过同 scalar 内部切点。"""

    tokens = encoding.tokens
    result = {0: 0, len(tokens): encoding.input_scalar_count}
    for index in range(1, len(tokens)):
        previous = tokens[index - 1]
        current = tokens[index]
        if previous.end_scalar == current.start_scalar:
            result[index] = current.start_scalar
    return result
