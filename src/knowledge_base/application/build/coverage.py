"""控制面从封存材料原字节独立复算合格证据与不可检索结构的完整覆盖。"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from uuid import UUID

from agent_contracts.knowledge.primitives import KnowledgeContractError, require_uuidv7_v1
from knowledge_base.application.build.evidence_segmentation import (
    CanonicalSafeBoundaryPolicyV1,
    FixedProseSegmentationV1,
    FixedSegmentationUnverifiable,
)
from knowledge_base.application.build.evidence_unit_builder import evidence_segment_locator_ref_v1
from knowledge_base.domain.analysis.table_rows import table_retrieval_text_v1
from knowledge_base.domain.build.build_execution import (
    BuildEvidenceByteRangeV1,
    BuildNonRetrievableSegmentV1,
    non_retrievable_segments_bytes_v1,
    read_non_retrievable_segments_v1,
)
from knowledge_base.domain.foundation.content import (
    NonRetrievableStructureSegmentV1,
    TableFragmentSegmentV1,
    TokenizerIdentityV1,
)
from knowledge_base.ports.build_finalization import BuildFinalizationSnapshotPort, CanonicalEvidenceVerifierPort
from knowledge_base.ports.content import TokenizerPort


class _DocumentCoverage:
    """从实际材料字节重建文档，材料标识与节点顺序不同时按原位置重读。"""

    def __init__(self, size: int, manifest: bytes) -> None:
        self.size = size
        self.manifest = manifest
        self.nodes: list[tuple[int, int, int, str]] = []
        self.in_order = True
        self.digest = hashlib.sha256()

    def append(self, start: int, end: int, ordinal: int, ref: str, raw: bytes) -> None:
        previous_end = self.nodes[-1][1] if self.nodes else 0
        self.in_order = self.in_order and start == previous_end and ordinal == len(self.nodes) + 1
        if self.in_order:
            self.digest.update(raw)
        self.nodes.append((start, end, ordinal, ref))


class BuildCoverageVerifierV1:
    """复用唯一分段与定位算法，声明计数不能替代原字节重新分词。"""

    def __init__(self, *, tokenizer: TokenizerPort, tokenizer_identity: TokenizerIdentityV1) -> None:
        """绑定当前制品核定的本地分词器及其文件身份。

        参数:
            tokenizer（TokenizerPort）表示按当前冻结文件加载的实际本地分词器。
            tokenizer_identity（TokenizerIdentityV1）表示候选登记并核验过的同一分词器身份。

        返回:
            None: 完成唯一分段器的初始化。
        """
        self._segmentation = FixedProseSegmentationV1(
            tokenizer=tokenizer, tokenizer_identity=tokenizer_identity,
            boundary_policy=CanonicalSafeBoundaryPolicyV1(),
        )

    async def verify(
        self, *, snapshot: BuildFinalizationSnapshotPort, canonical: CanonicalEvidenceVerifierPort,
        space_ref: str, knowledge_version_ref: str, attempt_ref: str, proposed_bytes: bytes,
        expected_objects: dict[str, int], expected_evidence_count: int,
    ) -> bytes:
        """逐材料核验全部证据及降级位置，并验证文档节点区间完整覆盖已接受长度。

        参数:
            snapshot（BuildFinalizationSnapshotPort）表示同一只读数据库事务内的受控材料与证据分页。
            canonical（CanonicalEvidenceVerifierPort）表示同版本根封存材料的固定读取端口。
            space_ref（str）表示已经核验的构建空间引用。
            knowledge_version_ref（str）表示当前尝试所属的知识版本引用。
            attempt_ref（str）表示唯一封存并已撤权的构建尝试引用。
            proposed_bytes（bytes）表示原成功撤权载荷中不可改写的降级声明。
            expected_objects（dict[str, int]）表示证据对象全集；本方法追加核验通过的材料原对象。
            expected_evidence_count（int）表示独立持久证据清单登记的完整单元数。

        返回:
            bytes: 与原声明逐字相等且经完整原字节重新计算的规范降级清单。
        """
        with canonical.open_materials(space_ref=space_ref, knowledge_version_ref=knowledge_version_ref,
                                     attempt_ref=attempt_ref) as read_material:
            return await self._verify_materials(snapshot, read_material, proposed_bytes,
                                                expected_objects, expected_evidence_count)

    async def _verify_materials(
        self, snapshot: BuildFinalizationSnapshotPort, read_material: Callable[[str, int], bytes],
        proposed_bytes: bytes, expected_objects: dict[str, int], expected_evidence_count: int,
    ) -> bytes:
        """在固定的封存目录与数据库快照内检查证据、节点和整文摘要。"""
        proposed = read_non_retrievable_segments_v1(proposed_bytes)
        observed: list[BuildNonRetrievableSegmentV1] = []
        documents: dict[str, _DocumentCoverage] = {}
        evidence_count = 0
        material_count = 0
        evidence_stream = snapshot.coverage_evidence()
        next_evidence = await anext(evidence_stream, None)
        async for material in snapshot.materials():
            material_ref = _text(material, "material_ref")
            require_uuidv7_v1(material_ref, field_name="material_ref")
            content_ref = _text(material, "content_object_ref")
            size = _int(material, "canonical_size_bytes")
            if content_ref != "sha256:" + _text(material, "material_content_digest_hex"):
                raise KnowledgeContractError("build_coverage_material_object_mismatch")
            raw = read_material(content_ref, size)
            if len(raw) != size or "sha256:" + hashlib.sha256(raw).hexdigest() != content_ref:
                raise KnowledgeContractError("build_coverage_material_bytes_mismatch")
            _register_document_node(documents, material, raw)
            if content_ref in expected_objects and expected_objects[content_ref] != size:
                raise KnowledgeContractError("build_coverage_object_size_conflict")
            expected_objects[content_ref] = size
            try:
                text = raw.decode("utf-8", errors="strict")
                kind = _text(material, "material_kind")
                if kind == "table":
                    segments = self._segmentation.segment_table_cells(canonical_table_text=text)
                elif kind == "prose":
                    segments = self._segmentation.segment_prose(canonical_text=text)
                else:
                    raise KnowledgeContractError("build_coverage_material_kind_invalid")
            except (UnicodeDecodeError, FixedSegmentationUnverifiable) as error:
                raise KnowledgeContractError("build_coverage_segmentation_invalid") from error
            # 页内存不随其他材料增长；这里仅保存单项 <=8 MiB 材料对应的证据元数据。
            rows: dict[str, Mapping[str, object]] = {}
            while next_evidence is not None:
                row_material = _text(next_evidence, "material_ref")
                require_uuidv7_v1(row_material, field_name="material_ref")
                if UUID(row_material).bytes < UUID(material_ref).bytes:
                    raise KnowledgeContractError("build_coverage_unregistered_evidence")
                if row_material != material_ref:
                    break
                row = next_evidence
                locator = _text(row, "stable_locator_ref")
                if locator in rows or len(rows) >= len(segments):
                    raise KnowledgeContractError("build_coverage_evidence_duplicated")
                rows[locator] = row
                next_evidence = await anext(evidence_stream, None)
            ordinal = 0
            for segment in segments:
                unit_kind = "table_fragment" if isinstance(segment, TableFragmentSegmentV1) else kind
                locator = evidence_segment_locator_ref_v1(
                    segment=segment, parent_stable_locator_ref=_text(material, "stable_locator_ref"),
                    unit_kind=unit_kind,
                )
                if isinstance(segment, NonRetrievableStructureSegmentV1):
                    if locator in rows:
                        raise KnowledgeContractError("build_coverage_degraded_segment_indexed")
                    observed.append(BuildNonRetrievableSegmentV1(
                        material_ref, locator, BuildEvidenceByteRangeV1(segment.start_byte, segment.end_byte_exclusive),
                        segment.token_count,
                    ))
                    continue
                matched_row = rows.pop(locator, None)
                retrieval_text = segment.retrieval_text if isinstance(segment, TableFragmentSegmentV1) else (
                    table_retrieval_text_v1(segment.text) if kind == "table" else segment.text
                )
                expected = {
                    "material_ref": material_ref, "unit_ordinal": ordinal, "unit_kind": unit_kind,
                    "parent_unit_ref": None, "parent_stable_locator_ref": _text(material, "stable_locator_ref"),
                    "content_byte_range": {"start_byte": segment.start_byte,
                                           "end_byte_exclusive": segment.end_byte_exclusive},
                    "token_range": {"start_token": segment.start_token,
                                    "end_token_exclusive": segment.end_token_exclusive},
                    "token_count": segment.token_count,
                    "content_digest_hex": hashlib.sha256(segment.text.encode("utf-8")).hexdigest(),
                    "retrieval_input_digest_hex": hashlib.sha256(retrieval_text.encode("utf-8")).hexdigest(),
                }
                if matched_row is None or any(matched_row.get(key) != value for key, value in expected.items()):
                    raise KnowledgeContractError("build_coverage_evidence_mismatch")
                ordinal += 1
            if rows:
                raise KnowledgeContractError("build_coverage_unregistered_evidence")
            evidence_count += ordinal
            material_count += 1
        if next_evidence is not None:
            raise KnowledgeContractError("build_coverage_unregistered_evidence")
        if material_count == 0 or evidence_count != expected_evidence_count:
            raise KnowledgeContractError("build_coverage_material_inventory_incomplete")
        document_count = 0
        async for document in snapshot.documents():
            identity = documents.pop(_text(document, "canonical_document_ref"), None)
            if identity is None:
                raise KnowledgeContractError("build_coverage_document_materials_missing")
            if (identity.size != _int(document, "size_bytes")
                    or identity.manifest.hex() != _text(document, "canonical_digest_hex")):
                raise KnowledgeContractError("build_coverage_document_identity_changed")
            reconstructed_digest = identity.digest
            previous_end = identity.nodes[-1][1]
            if not identity.in_order:
                previous_end = 0
                reconstructed_digest = hashlib.sha256()
                for ordinal, (start, end, node_ordinal, content_ref) in enumerate(sorted(identity.nodes), start=1):
                    if start != previous_end or node_ordinal != ordinal:
                        raise KnowledgeContractError("build_coverage_document_node_gap_or_duplicate")
                    reconstructed_digest.update(read_material(content_ref, end - start))
                    previous_end = end
            # canonical_digest 标识文档清单；重构正文必须匹配正文 CAS 引用。
            if (previous_end != identity.size
                    or "sha256:" + reconstructed_digest.hexdigest() != _text(document, "content_object_ref")):
                raise KnowledgeContractError("build_coverage_document_node_coverage_incomplete")
            document_count += 1
        if documents or document_count == 0:
            raise KnowledgeContractError("build_coverage_document_inventory_incomplete")
        result = non_retrievable_segments_bytes_v1(tuple(observed))
        if tuple(observed) != proposed or result != proposed_bytes:
            raise KnowledgeContractError("build_coverage_degradation_inventory_mismatch")
        return result


def _register_document_node(
    documents: dict[str, _DocumentCoverage], material: Mapping[str, object], raw: bytes,
) -> None:
    """分别核原文档身份与材料节点完整范围；不得用材料大小代替整文档覆盖。"""
    document_ref = _text(material, "canonical_document_ref")
    require_uuidv7_v1(document_ref, field_name="canonical_document_ref")
    total = _int(material, "canonical_document_size_bytes")
    try:
        digest = bytes.fromhex(_text(material, "canonical_digest_hex"))
    except ValueError as error:
        raise KnowledgeContractError("build_coverage_document_digest_invalid") from error
    metadata = material.get("material_metadata")
    parent = metadata.get("parent_locator") if isinstance(metadata, Mapping) else None
    span = parent.get("byte_range") if isinstance(parent, Mapping) else None
    if not isinstance(parent, Mapping) or parent.get("locator_kind") != "canonical_node" \
            or not isinstance(span, Mapping) or len(digest) != 32:
        raise KnowledgeContractError("build_coverage_document_locator_invalid")
    start, end, ordinal = _int(span, "start_byte"), _int(span, "end_byte_exclusive"), _int(parent, "node_ordinal")
    if not 0 <= start < end <= total or end - start != _int(material, "canonical_size_bytes") or ordinal <= 0:
        raise KnowledgeContractError("build_coverage_document_range_invalid")
    if document_ref not in documents:
        documents[document_ref] = _DocumentCoverage(total, digest)
    registered = documents[document_ref]
    if (registered.size, registered.manifest) != (total, digest):
        raise KnowledgeContractError("build_coverage_document_identity_changed")
    registered.append(start, end, ordinal, _text(material, "content_object_ref"), raw)


def _text(value: Mapping[str, object], key: str) -> str:
    """读取受控投影的必需非空文本，不默认或推断身份。"""
    result = value.get(key)
    if not isinstance(result, str) or not result:
        raise KnowledgeContractError("build_coverage_metadata_invalid")
    return result


def _int(value: Mapping[str, object], key: str) -> int:
    """读取真实整数边界，拒绝布尔和字符串数值。"""
    result = value.get(key)
    if type(result) is not int:
        raise KnowledgeContractError("build_coverage_metadata_invalid")
    return result
