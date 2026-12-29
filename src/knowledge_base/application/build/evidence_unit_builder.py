"""把稳定规范正文转换为可复算身份的检索证据单元。"""

from __future__ import annotations

import asyncio
import codecs
import struct
import uuid
from collections.abc import AsyncIterator
from hashlib import sha256
from typing import Final

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.application.build.evidence_segmentation import (
    CanonicalSafeBoundaryPolicyV1,
    FixedProseSegmentationV1,
    FixedSegmentationUnverifiable,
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
from knowledge_base.domain.foundation.content import (
    FixedProseSegmentV1,
    NonRetrievableStructureSegmentV1,
    TableFragmentSegmentV1,
    TokenizerIdentityV1,
)
from knowledge_base.ports.build_materials import (
    BuildMaterialContentHandlePort,
)
from knowledge_base.ports.content import TokenizerPort

__all__ = [
    "DeterministicEvidenceUnitBuilderV1",
    "EvidenceUnitBuildUnverifiable",
    "evidence_segment_locator_ref_v1",
]

_READ_CHUNK_BYTES: Final[int] = 1_048_576
_EVIDENCE_UUID_DOMAIN: Final[bytes] = b"knowledge_evidence_unit_ref_v1"
_UUID_RANDOM_BITS: Final[int] = 74
_UUID_RANDOM_B_MASK: Final[int] = (1 << 62) - 1


class EvidenceUnitBuildUnverifiable(RuntimeError):
    """材料正文、分段边界或派生身份无法按候选合同完整复算。"""


class DeterministicEvidenceUnitBuilderV1:
    """唯一生产证据构建器，生成正文、完整表格及需回读上下文的表格定位片段。

    正文只从调用期保持打开的稳定句柄读取；构建器不接受路径、外部 UUID、自由
    locator 或远端 tokenizer。每个单元的 UUIDv7 时间字段继承构建尝试，随机域
    由固定摘要输入产生，因此同一尝试重放保持相同，任一身份字段变化都会改变。
    """

    def __init__(
        self,
        *,
        tokenizer: TokenizerPort,
        tokenizer_identity: TokenizerIdentityV1,
    ) -> None:
        """绑定已完成四文件身份核验的本地 tokenizer。

        参数:
            tokenizer（TokenizerPort）表示对规范正文执行本地编码的分词端口。
            tokenizer_identity（TokenizerIdentityV1）表示候选合同锁定并已核验的分词器身份。
        """

        self._segmentation = FixedProseSegmentationV1(
            tokenizer=tokenizer,
            tokenizer_identity=tokenizer_identity,
            boundary_policy=CanonicalSafeBoundaryPolicyV1(),
        )

    async def iter_units(
        self,
        *,
        claim: BuildAttemptClaimV1,
        binding: BuildInputBindingV1,
        material: BuildInputMaterialV1,
        content: BuildMaterialContentHandlePort,
    ) -> AsyncIterator[BuildEvidenceUnitDraftV1 | BuildNonRetrievableSegmentV1]:
        """稳定读取一个材料，逐项产出证据草稿或不可检索结构片段。

        参数:
            claim（BuildAttemptClaimV1）表示当前数据库已领取的构建任务身份与租约。
            binding（BuildInputBindingV1）表示当前知识版本锁定的构建输入清单。
            material（BuildInputMaterialV1）表示清单中待转换的单个规范材料。
            content（BuildMaterialContentHandlePort）表示保持打开且可复核未变化的材料正文句柄。

        产出:
            BuildEvidenceUnitDraftV1 | BuildNonRetrievableSegmentV1: 证据草稿具有材料内零基序号和可复算身份；
                不可检索结构片段保留原材料字节范围与 token 数量，不占用证据草稿序号。
        """

        _require_builder_bindings(
            claim=claim,
            binding=binding,
            material=material,
            content=content,
        )
        canonical_text = _read_canonical_text(content=content, material=material)
        segments: tuple[FixedProseSegmentV1 | NonRetrievableStructureSegmentV1, ...]
        try:
            if material.material_kind == "prose":
                segments = self._segmentation.segment_prose(canonical_text=canonical_text)
            elif material.material_kind == "table":
                segments = self._segmentation.segment_table_cells(
                    canonical_table_text=canonical_text,
                )
            else:
                raise EvidenceUnitBuildUnverifiable("evidence_material_kind_invalid")
        except FixedSegmentationUnverifiable as error:
            raise EvidenceUnitBuildUnverifiable(str(error)) from error

        eligible_ordinal = 0
        for segment in segments:
            kind = "table_fragment" if isinstance(segment, TableFragmentSegmentV1) else material.material_kind
            locator_ref = evidence_segment_locator_ref_v1(
                segment=segment,
                parent_stable_locator_ref=material.stable_locator_ref,
                unit_kind=kind,
            )
            if isinstance(segment, NonRetrievableStructureSegmentV1):
                yield BuildNonRetrievableSegmentV1(
                    material.material_ref, locator_ref,
                    BuildEvidenceByteRangeV1(segment.start_byte, segment.end_byte_exclusive), segment.token_count,
                )
                await asyncio.sleep(0)
                continue
            evidence_unit_ref = _evidence_unit_ref(
                attempt_ref=claim.identity.attempt_ref,
                material_ref=material.material_ref,
                unit_ordinal=eligible_ordinal,
                stable_locator_ref=locator_ref,
            )
            encoded = segment.text.encode("utf-8", errors="strict")
            yield BuildEvidenceUnitDraftV1(
                evidence_unit_ref=evidence_unit_ref,
                parent_unit_ref=None,
                space_ref=claim.identity.space_ref,
                material_ref=material.material_ref,
                source_ref=material.source_ref,
                knowledge_version_ref=claim.knowledge_version_ref,
                attempt_ref=claim.identity.attempt_ref,
                worker_start_ref=claim.identity.worker_start_ref,
                source_snapshot_ref=binding.source_snapshot_ref,
                build_input_digest=binding.build_input_digest,
                unit_ordinal=eligible_ordinal,
                unit_kind=kind,
                stable_locator_ref=locator_ref,
                parent_stable_locator_ref=material.stable_locator_ref,
                token_range=BuildEvidenceTokenRangeV1(
                    start_token=segment.start_token,
                    end_token_exclusive=segment.end_token_exclusive,
                ),
                content_byte_range=BuildEvidenceByteRangeV1(
                    start_byte=segment.start_byte,
                    end_byte_exclusive=segment.end_byte_exclusive,
                ),
                text=segment.text,
                content_digest=sha256(encoded).digest(),
                token_count=segment.token_count,
                retrieval_text=segment.retrieval_text if isinstance(segment, TableFragmentSegmentV1) else None,
            )
            eligible_ordinal += 1
            await asyncio.sleep(0)


def _require_builder_bindings(
    *,
    claim: BuildAttemptClaimV1,
    binding: BuildInputBindingV1,
    material: BuildInputMaterialV1,
    content: BuildMaterialContentHandlePort,
) -> None:
    """在读取任何正文前核对任务、版本、材料和稳定句柄属于同一输入。"""

    if not isinstance(claim, BuildAttemptClaimV1):
        raise EvidenceUnitBuildUnverifiable("evidence_build_claim_invalid")
    if not isinstance(binding, BuildInputBindingV1):
        raise EvidenceUnitBuildUnverifiable("evidence_build_binding_invalid")
    if not isinstance(material, BuildInputMaterialV1):
        raise EvidenceUnitBuildUnverifiable("evidence_build_material_invalid")
    if binding.knowledge_version_ref != claim.knowledge_version_ref:
        raise EvidenceUnitBuildUnverifiable("evidence_build_version_mismatch")
    if material.canonical_size_bytes > CANONICAL_MATERIAL_MAXIMUM_BYTES_V1:
        raise EvidenceUnitBuildUnverifiable("evidence_material_size_limit_exceeded")
    try:
        observed_size = content.size_bytes
    except Exception as error:
        raise EvidenceUnitBuildUnverifiable("evidence_content_identity_unavailable") from error
    if type(observed_size) is not int or observed_size <= 0:
        raise EvidenceUnitBuildUnverifiable("evidence_content_identity_unavailable")
    if observed_size > CANONICAL_MATERIAL_MAXIMUM_BYTES_V1:
        raise EvidenceUnitBuildUnverifiable("evidence_material_size_limit_exceeded")
    try:
        observed_identity = (
            content.material_ref,
            content.canonical_document_ref,
            content.content_object_ref,
            content.canonical_document_digest,
        )
    except Exception as error:
        raise EvidenceUnitBuildUnverifiable("evidence_content_identity_unavailable") from error
    expected_identity = (
        material.material_ref,
        material.canonical_document_ref,
        material.content_object_ref,
        material.canonical_digest,
    )
    if observed_identity != expected_identity or observed_size != material.canonical_size_bytes:
        raise EvidenceUnitBuildUnverifiable("evidence_content_identity_mismatch")


def _read_canonical_text(
    *,
    content: BuildMaterialContentHandlePort,
    material: BuildInputMaterialV1,
) -> str:
    """流式校验完整 UTF-8 字节和摘要，再形成 tokenizer 所需的不可改文本。"""

    decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
    parts: list[str] = []
    digest = sha256()
    observed_size = 0
    try:
        content.verify_unchanged()
        for chunk in content.iter_chunks(chunk_size=_READ_CHUNK_BYTES):
            if not isinstance(chunk, bytes) or not chunk or len(chunk) > _READ_CHUNK_BYTES:
                raise EvidenceUnitBuildUnverifiable("evidence_content_chunk_invalid")
            observed_size += len(chunk)
            if observed_size > material.canonical_size_bytes:
                raise EvidenceUnitBuildUnverifiable("evidence_content_size_mismatch")
            digest.update(chunk)
            decoded = decoder.decode(chunk, final=False)
            if decoded:
                parts.append(decoded)
        final_text = decoder.decode(b"", final=True)
        if final_text:
            parts.append(final_text)
        content.verify_unchanged()
    except EvidenceUnitBuildUnverifiable:
        raise
    except UnicodeDecodeError as error:
        raise EvidenceUnitBuildUnverifiable("evidence_content_utf8_invalid") from error
    except Exception as error:
        raise EvidenceUnitBuildUnverifiable("evidence_content_read_failed") from error
    if observed_size != material.canonical_size_bytes:
        raise EvidenceUnitBuildUnverifiable("evidence_content_size_mismatch")
    expected_ref = "sha256:" + digest.hexdigest()
    if expected_ref != material.content_object_ref:
        raise EvidenceUnitBuildUnverifiable("evidence_content_digest_mismatch")
    if digest.digest() != material.material_content_digest:
        raise EvidenceUnitBuildUnverifiable("evidence_material_content_digest_mismatch")
    canonical_text = "".join(parts)
    if not canonical_text:
        raise EvidenceUnitBuildUnverifiable("evidence_content_empty")
    return canonical_text


def evidence_segment_locator_ref_v1(
    *,
    segment: FixedProseSegmentV1 | NonRetrievableStructureSegmentV1,
    parent_stable_locator_ref: str,
    unit_kind: str,
) -> str:
    """对 EvidenceUnitLocatorV1 的 RFC 8785 字节求 SHA-256。

    参数:
        segment（FixedProseSegmentV1 | NonRetrievableStructureSegmentV1）表示唯一分段算法产生的
            完整合格片段或不可检索结构。
        parent_stable_locator_ref（str）表示原材料父节点的不可变定位摘要。
        unit_kind（str）表示目录登记的证据单元类型，参与定位对象摘要。

    返回:
        str: 完整定位对象的 SHA-256 摘要引用。
    """

    canonical = canonical_json_bytes_v1(
        {
            "content_byte_range": {
                "end_byte_exclusive": segment.end_byte_exclusive,
                "start_byte": segment.start_byte,
            },
            "parent_stable_locator_ref": parent_stable_locator_ref,
            "schema_id": "EvidenceUnitLocatorV1",
            "token_range": {
                "end_token_exclusive": segment.end_token_exclusive,
                "start_token": segment.start_token,
            },
            "unit_kind": unit_kind,
            "unit_ordinal": segment.ordinal,
        }
    )
    return "sha256:" + sha256(canonical).hexdigest()


def _evidence_unit_ref(
    *,
    attempt_ref: str,
    material_ref: str,
    unit_ordinal: int,
    stable_locator_ref: str,
) -> str:
    """继承尝试时间戳并用锁定摘要高 74 位形成确定性 UUIDv7。"""

    attempt = uuid.UUID(attempt_ref)
    material = uuid.UUID(material_ref)
    digest = sha256(
        b"".join(
            (
                _EVIDENCE_UUID_DOMAIN,
                attempt.bytes,
                material.bytes,
                struct.pack("!q", unit_ordinal),
                stable_locator_ref.encode("utf-8", errors="strict"),
            )
        )
    ).digest()
    random_bits = int.from_bytes(digest, "big") >> (256 - _UUID_RANDOM_BITS)
    random_a = random_bits >> 62
    random_b = random_bits & _UUID_RANDOM_B_MASK
    timestamp_ms = attempt.int >> 80
    value = timestamp_ms << 80 | 0x7 << 76 | random_a << 64 | 0b10 << 62 | random_b
    return str(uuid.UUID(int=value))
