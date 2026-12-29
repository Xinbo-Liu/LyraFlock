"""验证多节点材料原字节、降级完整清单和规范文档全节点覆盖。"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import cast

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.application.build.coverage import BuildCoverageVerifierV1
from knowledge_base.application.build.evidence_segmentation import (
    CanonicalSafeBoundaryPolicyV1,
    FixedProseSegmentationV1,
)
from knowledge_base.application.build.evidence_unit_builder import evidence_segment_locator_ref_v1
from knowledge_base.domain.build.build_execution import (
    BuildNonRetrievableSegmentV1,
    non_retrievable_segments_bytes_v1,
)
from knowledge_base.domain.foundation.content import TableFragmentSegmentV1
from knowledge_base.ports.build_finalization import BuildFinalizationSnapshotPort, CanonicalEvidenceVerifierPort
from tests.unit.knowledge_base.import_processing._xlsx_native_evidence_test_support import _ScalarTokenizer

_SPACE = "01940000-0000-7000-8000-000000000001"
_VERSION = "01940000-0000-7000-8000-000000000002"
_ATTEMPT = "01940000-0000-7000-8000-000000000003"
_DOCUMENT = "01940000-0000-7000-8000-000000000004"


class _CoverageSnapshot:
    """使用真实分段算法准备同文档两个完整节点，正文只由独立内容端口读取。"""

    def __init__(self) -> None:
        self.material_rows: list[dict[str, object]] = []
        self.evidence_rows: list[dict[str, object]] = []
        self.objects: dict[str, bytes] = {}
        self.object_reads = 0
        self.degraded: list[BuildNonRetrievableSegmentV1] = []
        chunks = (b"a" * 200, b"\n" + b"b" * 513)
        document_content_digest = hashlib.sha256(b"".join(chunks)).hexdigest()
        # 正式导入分别保存文档清单摘要和正文对象摘要；二者不能用同一夹具值代替。
        document_digest = hashlib.sha256(b"canonical document manifest").hexdigest()
        tokenizer = _ScalarTokenizer()
        segmentation = FixedProseSegmentationV1(
            tokenizer=tokenizer, tokenizer_identity=tokenizer.identity, boundary_policy=CanonicalSafeBoundaryPolicyV1(),
        )
        start = 0
        for ordinal, raw in enumerate(chunks, start=1):
            ref = f"01940000-0000-7000-8000-{ordinal+10:012d}"
            content = hashlib.sha256(raw).hexdigest()
            self.objects["sha256:" + content] = raw
            locator = "sha256:" + str(ordinal) * 64
            material = {
                "material_ref": ref, "material_kind": "table", "stable_locator_ref": locator,
                "content_object_ref": "sha256:" + content, "material_content_digest_hex": content,
                "canonical_size_bytes": len(raw), "canonical_document_size_bytes": sum(map(len, chunks)),
                "canonical_document_ref": _DOCUMENT, "canonical_digest_hex": document_digest,
                "material_metadata": {"parent_locator": {
                    "locator_kind": "canonical_node", "node_ordinal": ordinal,
                    "byte_range": {"start_byte": start, "end_byte_exclusive": start + len(raw)},
                }},
            }
            self.material_rows.append(material)
            for segment in segmentation.segment_table_cells(canonical_table_text=raw.decode()):
                kind = "table_fragment" if isinstance(segment, TableFragmentSegmentV1) else "table"
                unit_locator = evidence_segment_locator_ref_v1(
                    segment=segment, parent_stable_locator_ref=locator, unit_kind=kind,
                )
                retrieval = segment.retrieval_text if isinstance(segment, TableFragmentSegmentV1) else segment.text
                self.evidence_rows.append({
                    "material_ref": ref, "stable_locator_ref": unit_locator, "unit_ordinal": segment.ordinal,
                    "unit_kind": kind, "parent_unit_ref": None, "parent_stable_locator_ref": locator,
                    "content_byte_range": {"start_byte": segment.start_byte,
                                           "end_byte_exclusive": segment.end_byte_exclusive},
                    "token_range": {"start_token": segment.start_token,
                                    "end_token_exclusive": segment.end_token_exclusive},
                    "token_count": segment.token_count,
                    "content_digest_hex": hashlib.sha256(segment.text.encode()).hexdigest(),
                    "retrieval_input_digest_hex": hashlib.sha256(retrieval.encode()).hexdigest(),
                })
            start += len(raw)
        self.document = {"canonical_document_ref": _DOCUMENT, "size_bytes": start,
                         "canonical_digest_hex": document_digest,
                         "content_object_ref": "sha256:" + document_content_digest}

    async def materials(self) -> AsyncIterator[Mapping[str, object]]:
        for row in self.material_rows:
            yield row

    async def documents(self) -> AsyncIterator[Mapping[str, object]]:
        yield self.document

    async def coverage_evidence(self) -> AsyncIterator[Mapping[str, object]]:
        for row in self.evidence_rows:
            yield row

    @contextmanager
    def open_materials(self, **identity: str) -> Iterator[Callable[[str, int], bytes]]:
        assert identity == {"space_ref": _SPACE, "knowledge_version_ref": _VERSION, "attempt_ref": _ATTEMPT}
        yield self._read_object

    def _read_object(self, content_object_ref: str, expected_size_bytes: int) -> bytes:
        self.object_reads += 1
        raw = self.objects[content_object_ref]
        assert len(raw) == expected_size_bytes
        return raw


def _verify(snapshot: _CoverageSnapshot, proposed: bytes | None = None) -> dict[str, int]:
    """使用独立端口回读真实两节点内容，输出必须覆盖全部材料和证据对象。"""
    tokenizer = _ScalarTokenizer()
    verifier = BuildCoverageVerifierV1(tokenizer=tokenizer, tokenizer_identity=tokenizer.identity)
    expected: dict[str, int] = {}
    declaration = non_retrievable_segments_bytes_v1(tuple(snapshot.degraded)) if proposed is None else proposed
    assert asyncio.run(verifier.verify(
        # 故障注入替身：只提供本次核验分页，按用例注入节点缺失或重复声明。
        snapshot=cast(BuildFinalizationSnapshotPort, snapshot),
        # 故障注入替身：同夹具返回对应原对象字节，供独立覆盖复算发现声明不一致。
        canonical=cast(CanonicalEvidenceVerifierPort, snapshot),
        space_ref=_SPACE, knowledge_version_ref=_VERSION, attempt_ref=_ATTEMPT,
        proposed_bytes=declaration, expected_objects=expected, expected_evidence_count=3,
    )) == declaration
    return expected


@pytest.mark.parametrize("reverse_ids", [False, True])
def test_multinode_materials_retain_original_bytes_and_index_oversized_groups(reverse_ids: bool) -> None:
    """材料大小不同于整文档大小仍能完成；超长节点的定位片段由控制侧独立复算。"""
    snapshot = _CoverageSnapshot()
    if reverse_ids:
        first, second = (str(row["material_ref"]) for row in snapshot.material_rows)
        remap = {first: second, second: first}
        for row in (*snapshot.material_rows, *snapshot.evidence_rows):
            row["material_ref"] = remap[str(row["material_ref"])]
        snapshot.material_rows.reverse()
        snapshot.evidence_rows.sort(key=lambda row: str(row["material_ref"]))
    assert _verify(snapshot) == {key: len(value) for key, value in snapshot.objects.items()}
    assert snapshot.object_reads == (4 if reverse_ids else 2)
    assert len(snapshot.evidence_rows) == 3 and snapshot.degraded == []


@pytest.mark.parametrize("mutation", [
    "fragment_missing", "false_count", "wrong_projection",
    "missing_node", "wrong_document_digest", "wrong_document_content_ref",
    "zero_evidence_material", "duplicate_evidence", "unknown_material",
])
def test_control_independently_rejects_omitted_coverage_and_worker_token_claims(mutation: str) -> None:
    """ worker 声明不能替代真实 tokenizer 和整文档重构；任何漏节点均拒绝成功采用。"""
    snapshot = _CoverageSnapshot()
    proposed = None
    if mutation == "fragment_missing":
        snapshot.evidence_rows.pop()
    elif mutation == "false_count":
        count = snapshot.evidence_rows[-1]["token_count"]
        assert isinstance(count, int)
        snapshot.evidence_rows[-1]["token_count"] = count + 1
    elif mutation == "wrong_projection":
        snapshot.evidence_rows[-1]["retrieval_input_digest_hex"] = "f" * 64
    elif mutation == "missing_node":
        snapshot.material_rows.pop()
        proposed = non_retrievable_segments_bytes_v1(())
    elif mutation == "wrong_document_digest":
        snapshot.document["canonical_digest_hex"] = "f" * 64
    elif mutation == "wrong_document_content_ref":
        snapshot.document["content_object_ref"] = "sha256:" + "f" * 64
    elif mutation == "zero_evidence_material":
        snapshot.evidence_rows = snapshot.evidence_rows[1:]
    elif mutation == "duplicate_evidence":
        snapshot.evidence_rows.insert(0, dict(snapshot.evidence_rows[0]))
    else:
        snapshot.evidence_rows.append(dict(snapshot.evidence_rows[-1]) | {
            "material_ref": "01940000-0000-7000-8000-000000000999",
        })
    with pytest.raises(KnowledgeContractError, match="build_coverage_"):
        _verify(snapshot, proposed)
