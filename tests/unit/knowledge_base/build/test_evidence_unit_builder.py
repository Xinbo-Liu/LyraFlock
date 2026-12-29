"""确定性 prose/table 边界、定位和 UUIDv7 证据构建测试。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from knowledge_base.application.build.evidence_segmentation import (
    CanonicalSafeBoundaryPolicyV1,
    FixedProseSegmentationV1,
    FixedSegmentationUnverifiable,
)
from knowledge_base.application.build.evidence_unit_builder import (
    DeterministicEvidenceUnitBuilderV1,
    EvidenceUnitBuildUnverifiable,
)
from knowledge_base.domain.build.build_attempts import BuildAttemptClaimV1
from knowledge_base.domain.build.build_execution import (
    BuildEvidenceByteRangeV1,
    BuildEvidenceTokenRangeV1,
    BuildEvidenceUnitDraftV1,
    BuildNonRetrievableSegmentV1,
)
from knowledge_base.domain.build.build_input import (
    CANONICAL_MATERIAL_MAXIMUM_BYTES_V1,
    BuildInputBindingV1,
    BuildInputMaterialV1,
)
from knowledge_base.domain.build.vector_build import BuildAttemptIdentityV1
from knowledge_base.domain.foundation.content import (
    TokenizerEncodingV1,
    TokenizerIdentityV1,
    TokenizerTokenV1,
)

_TOKENIZER_IDENTITY = TokenizerIdentityV1(
    component_id="fixture-tokenizer-1",
    repository="fixture/tokenizer",
    revision="a" * 40,
)
_UUID7_TIMESTAMP = 0x0198F0A12345
_STARTED_AT = datetime(2026, 8, 31, tzinfo=UTC)


def test_build_ranges_use_storage_neutral_signed_64bit_boundary() -> None:
    """领域区间只表达稳定 64-bit 上界，不把 PostgreSQL 实现写进中立值对象。"""

    maximum = (1 << 63) - 1
    assert BuildEvidenceByteRangeV1(maximum - 1, maximum).end_byte_exclusive == maximum
    assert BuildEvidenceTokenRangeV1(maximum - 1, maximum).end_token_exclusive == maximum
    with pytest.raises(KnowledgeContractError):
        BuildEvidenceByteRangeV1(maximum, maximum + 1)
    with pytest.raises(KnowledgeContractError):
        BuildEvidenceTokenRangeV1(maximum, maximum + 1)

def _uuid7(sequence: int, *, timestamp: int = _UUID7_TIMESTAMP) -> str:
    """生成带显式时间字段的规范 UUIDv7 测试身份。"""

    value = (timestamp << 80) | (0x7 << 76) | ((sequence & 0xFFF) << 64)
    value |= (0b10 << 62) | sequence
    return str(uuid.UUID(int=value))


def _claim(*, attempt_sequence: int = 2, timestamp: int = _UUID7_TIMESTAMP) -> BuildAttemptClaimV1:
    """形成数据库已领取且身份自洽的构建任务。"""

    space_ref = _uuid7(1)
    attempt_ref = _uuid7(attempt_sequence, timestamp=timestamp)
    return BuildAttemptClaimV1(
        identity=BuildAttemptIdentityV1(
            space_ref=space_ref,
            attempt_ref=attempt_ref,
            collection_ref=f"kb_{space_ref.replace('-', '')}_{attempt_ref.replace('-', '')}",
            writer_credential_ref=_uuid7(3),
            started_at=_STARTED_AT,
            credential_expires_at=_STARTED_AT + timedelta(hours=24),
            worker_start_ref=_uuid7(4),
            state="running",
        ),
        knowledge_version_ref=_uuid7(5),
        created_operation_ref=_uuid7(6),
        heartbeat_boottime_ns=1,
    )


def _binding(claim: BuildAttemptClaimV1) -> BuildInputBindingV1:
    """形成与任务知识版本绑定的固定构建输入。"""

    return BuildInputBindingV1(
        source_snapshot_ref="sha256:" + "11" * 32,
        build_input_digest=b"b" * 32,
        built_access_revision=1,
        operation_accepted_at=_STARTED_AT,
        knowledge_version_ref=claim.knowledge_version_ref,
    )


def _material(payload: bytes, *, material_kind: str = "prose") -> BuildInputMaterialV1:
    """形成完整规范正文就是材料正文的构建输入。"""

    digest = sha256(payload).digest()
    return BuildInputMaterialV1(
        material_ref=_uuid7(10),
        source_ref=_uuid7(11),
        source_version_ref=_uuid7(12),
        source_version_digest=b"s" * 32,
        rights_effective_at=_STARTED_AT - timedelta(days=1),
        rights_expires_at=_STARTED_AT + timedelta(days=1),
        business_effective_at=None,
        business_timezone="Asia/Shanghai",
        source_label="测试来源",
        version_label="v1",
        classification_ref="organization_private",
        canonical_document_ref=_uuid7(13),
        content_object_ref="sha256:" + digest.hex(),
        canonical_digest=b"c" * 32,
        canonical_size_bytes=len(payload),
        material_kind=material_kind,
        stable_locator_ref="sha256:" + "44" * 32,
        material_content_digest=digest,
        material_derivation_digest=b"d" * 32,
        material_metadata={},
        acl_policy_ref=_uuid7(14),
        acl_policy_version=1,
    )


class _StableContent:
    """按固定字节返回完整流和范围流的稳定材料句柄。"""

    def __init__(self, *, payload: bytes, material: BuildInputMaterialV1) -> None:
        self._payload = payload
        self._material = material

    @property
    def descriptor(self) -> int:
        """返回不会被生产代码解释为路径的测试描述符。"""

        return 17

    @property
    def size_bytes(self) -> int:
        """返回打开时固定长度。"""

        return len(self._payload)

    @property
    def material_ref(self) -> str:
        """返回句柄绑定的材料。"""

        return self._material.material_ref

    @property
    def canonical_document_ref(self) -> str:
        """返回句柄绑定的规范文档。"""

        return self._material.canonical_document_ref

    @property
    def content_object_ref(self) -> str:
        """返回从完整字节派生的内容引用。"""

        return self._material.content_object_ref

    @property
    def canonical_document_digest(self) -> bytes:
        """返回规范文档结果对象的摘要。"""

        return self._material.canonical_digest

    def iter_chunks(self, *, chunk_size: int = 1_048_576) -> Iterator[bytes]:
        """按调用方固定块长输出完整字节。"""

        for offset in range(0, len(self._payload), chunk_size):
            yield self._payload[offset : offset + chunk_size]

    def iter_range_chunks(
        self,
        *,
        start_byte: int,
        end_byte_exclusive: int,
        chunk_size: int = 65_536,
    ) -> Iterator[bytes]:
        """输出一个绝对半开字节范围。"""

        selected = self._payload[start_byte:end_byte_exclusive]
        for offset in range(0, len(selected), chunk_size):
            yield selected[offset : offset + chunk_size]

    def verify_unchanged(self) -> None:
        """测试句柄没有外部可变状态。"""


class _UnreadOversizeContent(_StableContent):
    """暴露超限元数据，并记录生产实现是否错误开始读取。"""

    def __init__(self, *, material: BuildInputMaterialV1) -> None:
        super().__init__(payload=b"x", material=material)
        self.iter_chunks_called = False

    @property
    def size_bytes(self) -> int:
        """返回刚超过锁定上限的固定长度。"""

        return CANONICAL_MATERIAL_MAXIMUM_BYTES_V1 + 1

    def iter_chunks(self, *, chunk_size: int = 1_048_576) -> Iterator[bytes]:
        """记录越界读取；正确实现不会进入本方法。"""

        del chunk_size
        self.iter_chunks_called = True
        yield b"x"


class _WordTokenizer:
    """把 wN 视为稳定令牌，并让 offset 覆盖词后的单个空格。"""

    @property
    def identity(self) -> TokenizerIdentityV1:
        """返回候选锁定文件身份，算法行为由单测显式控制。"""

        return _TOKENIZER_IDENTITY

    def count_tokens(self, text: str) -> int:
        """返回与 encode 完全同源的数量。"""

        return len(self.encode(text).tokens)

    def encode(self, text: str) -> TokenizerEncodingV1:
        """形成对切片保持相同 ID 的完整 scalar offset。"""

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
        return TokenizerEncodingV1(input_scalar_count=len(text), tokens=tuple(tokens))


def _word_text(count: int) -> str:
    """返回令牌 ID 从零连续的规范测试正文。"""

    return " ".join(f"w{index}" for index in range(count))


async def _collect(
    builder: DeterministicEvidenceUnitBuilderV1,
    *,
    claim: BuildAttemptClaimV1,
    binding: BuildInputBindingV1,
    material: BuildInputMaterialV1,
    content: _StableContent,
) -> tuple[BuildEvidenceUnitDraftV1 | BuildNonRetrievableSegmentV1, ...]:
    """在一个句柄生命周期内收集异步证据流。"""

    result: list[BuildEvidenceUnitDraftV1 | BuildNonRetrievableSegmentV1] = []
    iterator: AsyncIterator[BuildEvidenceUnitDraftV1 | BuildNonRetrievableSegmentV1] = builder.iter_units(
        claim=claim,
        binding=binding,
        material=material,
        content=content,
    )
    async for unit in iterator:
        result.append(unit)
    return tuple(result)


def _retrievable_units(
    rows: tuple[BuildEvidenceUnitDraftV1 | BuildNonRetrievableSegmentV1, ...],
) -> tuple[BuildEvidenceUnitDraftV1, ...]:
    """正向样例须全部形成可检索单元，不能过滤掉意外产生的降级声明。"""
    result: list[BuildEvidenceUnitDraftV1] = []
    for row in rows:
        assert isinstance(row, BuildEvidenceUnitDraftV1)
        result.append(row)
    return tuple(result)


def test_canonical_boundary_policy_selects_target_and_exact_overlap() -> None:
    """600 token 正文唯一形成 384 token 首段和从 320 开始的末段。"""

    text = _word_text(600)
    service = FixedProseSegmentationV1(
        tokenizer=_WordTokenizer(),
        tokenizer_identity=_TOKENIZER_IDENTITY,
        boundary_policy=CanonicalSafeBoundaryPolicyV1(),
    )

    result = service.segment_prose(canonical_text=text)

    assert [(item.start_token, item.end_token_exclusive) for item in result] == [
        (0, 384),
        (320, 600),
    ]
    assert [item.token_count for item in result] == [384, 280]


def test_prose_builder_replays_uuid_locator_ranges_and_content_exactly() -> None:
    """同任务重放保持全字段一致，换任务同时改变 UUID 时间与随机域。"""

    text = _word_text(600)
    payload = text.encode("utf-8")
    material = _material(payload)
    claim = _claim()
    binding = _binding(claim)
    builder = DeterministicEvidenceUnitBuilderV1(
        tokenizer=_WordTokenizer(),
        tokenizer_identity=_TOKENIZER_IDENTITY,
    )
    content = _StableContent(payload=payload, material=material)

    first = asyncio.run(_collect(builder, claim=claim, binding=binding, material=material, content=content))
    replay = asyncio.run(_collect(builder, claim=claim, binding=binding, material=material, content=content))

    assert first == replay
    first = _retrievable_units(first)
    assert [item.unit_ordinal for item in first] == [0, 1]
    assert [(item.token_range.start_token, item.token_range.end_token_exclusive) for item in first] == [
        (0, 384),
        (320, 600),
    ]
    for unit in first:
        parsed = uuid.UUID(unit.evidence_unit_ref)
        assert parsed.version == 7
        assert parsed.variant == uuid.RFC_4122
        assert parsed.int >> 80 == uuid.UUID(claim.identity.attempt_ref).int >> 80
        locator = canonical_json_bytes_v1(
            {
                "content_byte_range": {
                    "end_byte_exclusive": unit.content_byte_range.end_byte_exclusive,
                    "start_byte": unit.content_byte_range.start_byte,
                },
                "parent_stable_locator_ref": material.stable_locator_ref,
                "schema_id": "EvidenceUnitLocatorV1",
                "token_range": {
                    "end_token_exclusive": unit.token_range.end_token_exclusive,
                    "start_token": unit.token_range.start_token,
                },
                "unit_kind": "prose",
                "unit_ordinal": unit.unit_ordinal,
            }
        )
        assert unit.stable_locator_ref == "sha256:" + sha256(locator).hexdigest()
        selected = payload[unit.content_byte_range.start_byte : unit.content_byte_range.end_byte_exclusive]
        assert selected == unit.text.encode("utf-8")
        assert unit.content_digest == sha256(selected).digest()

    changed_claim = _claim(attempt_sequence=22, timestamp=_UUID7_TIMESTAMP + 1)
    changed = asyncio.run(
        _collect(
            builder,
            claim=changed_claim,
            binding=_binding(changed_claim),
            material=material,
            content=content,
        )
    )
    changed = _retrievable_units(changed)
    assert [unit.evidence_unit_ref for unit in changed] != [unit.evidence_unit_ref for unit in first]
    assert all(uuid.UUID(unit.evidence_unit_ref).int >> 80 == _UUID7_TIMESTAMP + 1 for unit in changed)


@pytest.mark.parametrize("token_count", [1, 512])
def test_table_builder_keeps_entire_material_as_one_unit(token_count: int) -> None:
    """合法表格边界值始终只有一个完整证据单元，不拆行或单元格。"""

    payload = _word_text(token_count).encode("utf-8")
    material = _material(payload, material_kind="table")
    claim = _claim()
    units = asyncio.run(
        _collect(
            DeterministicEvidenceUnitBuilderV1(
                tokenizer=_WordTokenizer(),
                tokenizer_identity=_TOKENIZER_IDENTITY,
            ),
            claim=claim,
            binding=_binding(claim),
            material=material,
            content=_StableContent(payload=payload, material=material),
        )
    )

    units = _retrievable_units(units)
    assert len(units) == 1
    assert units[0].unit_kind == "table"
    assert units[0].text.encode("utf-8") == payload
    assert units[0].token_count == token_count


def test_table_builder_indexes_long_table_without_changing_original_ranges() -> None:
    """超长表格建立需回读上下文的定位片段，原字节、摘要和词元范围保持真实。"""

    payload = _word_text(513).encode("utf-8")
    material = _material(payload, material_kind="table")
    claim = _claim()

    result = asyncio.run(
            _collect(
                DeterministicEvidenceUnitBuilderV1(
                    tokenizer=_WordTokenizer(),
                    tokenizer_identity=_TOKENIZER_IDENTITY,
                ),
                claim=claim,
                binding=_binding(claim),
                material=material,
                content=_StableContent(payload=payload, material=material),
            )
    )
    assert len(result) == 2
    assert all(isinstance(item, BuildEvidenceUnitDraftV1) and item.unit_kind == "table_fragment" for item in result)
    assert result[0].content_byte_range.start_byte == 0
    assert result[-1].content_byte_range.end_byte_exclusive == len(payload)
    assert all(isinstance(item, BuildEvidenceUnitDraftV1) and item.token_count <= 512
               and item.retrieval_text == item.text for item in result)


def test_builder_rejects_non_utf8_and_material_digest_mismatch_before_tokenization() -> None:
    """原始正文解码或材料摘要不可信时不得形成局部证据。"""

    claim = _claim()
    invalid_utf8 = b"valid-prefix\xff"
    material = _material(invalid_utf8)
    builder = DeterministicEvidenceUnitBuilderV1(
        tokenizer=_WordTokenizer(),
        tokenizer_identity=_TOKENIZER_IDENTITY,
    )
    with pytest.raises(EvidenceUnitBuildUnverifiable, match="evidence_content_utf8_invalid"):
        asyncio.run(
            _collect(
                builder,
                claim=claim,
                binding=_binding(claim),
                material=material,
                content=_StableContent(payload=invalid_utf8, material=material),
            )
        )

    payload = _word_text(2).encode("utf-8")
    valid = _material(payload)
    mismatched_material = replace(valid, material_content_digest=b"x" * 32)
    with pytest.raises(
        EvidenceUnitBuildUnverifiable,
        match="evidence_material_content_digest_mismatch",
    ):
        asyncio.run(
            _collect(
                builder,
                claim=claim,
                binding=_binding(claim),
                material=mismatched_material,
                content=_StableContent(payload=payload, material=mismatched_material),
            )
        )


def test_builder_rejects_oversize_material_before_read_or_tokenizer_allocation() -> None:
    """8 MiB+1 元数据必须在正文读取和完整 tokenizer 分配前失败关闭。"""

    payload = b"x"
    material = _material(payload)
    forged = replace(material, canonical_size_bytes=CANONICAL_MATERIAL_MAXIMUM_BYTES_V1)
    content = _UnreadOversizeContent(material=forged)
    claim = _claim()

    with pytest.raises(
        EvidenceUnitBuildUnverifiable,
        match="evidence_material_size_limit_exceeded",
    ):
        asyncio.run(
            _collect(
                DeterministicEvidenceUnitBuilderV1(
                    tokenizer=_WordTokenizer(),
                    tokenizer_identity=_TOKENIZER_IDENTITY,
                ),
                claim=claim,
                binding=_binding(claim),
                material=forged,
                content=content,
            )
        )

    assert content.iter_chunks_called is False


def test_build_input_rejects_material_size_over_locked_limit() -> None:
    """PostgreSQL 结果恢复为领域值时同样不得接受 8 MiB+1。"""

    material = _material(b"x")

    with pytest.raises(ValueError, match="8 MiB"):
        replace(
            material,
            canonical_size_bytes=CANONICAL_MATERIAL_MAXIMUM_BYTES_V1 + 1,
        )


def test_boundary_policy_rejects_when_byte_fallback_offsets_leave_no_safe_plan() -> None:
    """数量满足也不能在同一 scalar 的多个 byte-fallback token 中间切分。"""

    class _UnsafeTokenizer(_WordTokenizer):
        def encode(self, text: str) -> TokenizerEncodingV1:
            del text
            tokens = tuple(TokenizerTokenV1(token_id=index, start_scalar=0, end_scalar=1) for index in range(513))
            return TokenizerEncodingV1(input_scalar_count=1, tokens=tokens)

    with pytest.raises(
        FixedSegmentationUnverifiable,
        match="canonical_safe_boundary_unavailable",
    ):
        CanonicalSafeBoundaryPolicyV1().plan_prose(
            text="甲",
            tokenizer=_UnsafeTokenizer(),
            target_tokens=384,
            maximum_tokens=512,
            overlap_tokens=64,
        )
