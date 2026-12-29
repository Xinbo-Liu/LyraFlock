"""从同一稳定句柄核验并读取已授权空间的原文件、材料和切片。"""

from __future__ import annotations

import codecs
import hashlib
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypedDict

from agent_contracts.knowledge.table import table_row_scalar_ranges_v1
from agent_contracts.knowledge.table_reading import readable_material_text_v1
from knowledge_base.adapters.embedding_instance import effective_candidate_v1
from knowledge_base.adapters.filesystem.content_addressed_store import (
    PosixContentAddressedReadHandleV1,
    PosixContentAddressedStore,
    Sha256TwoLevelContentAddressedPathPolicyV1,
)
from knowledge_base.application.build.evidence_segmentation import FixedProseSegmentationV1
from knowledge_base.application.preview import PREVIEW_PAGE_SIZE, PREVIEW_TEXT_BYTES
from knowledge_base.domain.analysis.table_rows import table_fragment_retrieval_texts_v1
from knowledge_base.domain.build.build_input import CANONICAL_MATERIAL_MAXIMUM_BYTES_V1
from knowledge_base.domain.foundation.content import NonRetrievableStructureSegmentV1
from knowledge_base.domain.import_processing.imports import MAX_IMPORT_FILE_BYTES


class _CasPreviewV1(TypedDict):
    """一次 CAS 文本预览的固定安全字段。"""

    text: str
    truncated: bool


class _CasSegmentV1(TypedDict):
    """一次 CAS 分段的固定安全字段。"""

    start_byte: int
    end_byte_exclusive: int
    text: str


class _CasSegmentPageV1(TypedDict):
    """一次材料分段页的固定返回形状。"""

    items: list[_CasSegmentV1]
    next_start_byte: int | None
    non_retrievable_count: int


def read_cas_preview_batch(
    *,
    root: Path,
    owner_uid: int,
    items: object,
) -> list[_CasPreviewV1]:
    """逐份核验有界材料，按材料类型生成预览；输出最多 4096 字节的完整 UTF-8 字符。"""
    if not isinstance(items, list) or not 1 <= len(items) <= PREVIEW_PAGE_SIZE:
        raise ValueError("preview_batch_invalid")
    store = PosixContentAddressedStore(root=root, path_policy=Sha256TwoLevelContentAddressedPathPolicyV1())
    result: list[_CasPreviewV1] = []
    for item in items:
        if (
            not isinstance(item, dict)
            or set(item) != {"digest", "size_bytes", "material_kind"}
            or item["material_kind"] not in ("prose", "table")
        ):
            raise ValueError("preview_object_invalid")
        # 单份材料沿用导入上限，逐份释放；生成预览不改变 CAS 字节、摘要或证据定位。
        original = b"".join(
            _verified_material_chunks(store, owner_uid, {"digest": item["digest"], "size_bytes": item["size_bytes"]})
        ).decode("utf-8")
        readable = (
            readable_material_text_v1(original) if item["material_kind"] == "table" else original
        ).encode("utf-8")
        truncated = len(readable) > PREVIEW_TEXT_BYTES
        text = codecs.getincrementaldecoder("utf-8")("strict").decode(
            readable[:PREVIEW_TEXT_BYTES], final=not truncated
        )
        result.append(_CasPreviewV1(text=text, truncated=truncated))
    return result


def _verified_material_chunks(store: PosixContentAddressedStore, owner_uid: int, item: object) -> Iterator[bytes]:
    """核验 CAS 文件属主、大小、UTF-8 和完整摘要；调用方须完整消耗生成器后才能使用内容。"""
    if not isinstance(item, dict) or set(item) != {"digest", "size_bytes"}:
        raise ValueError("preview_object_invalid")
    size = item["size_bytes"]
    if type(size) is not int or not 0 < size <= CANONICAL_MATERIAL_MAXIMUM_BYTES_V1:
        raise ValueError("preview_size_invalid")
    with store.open(expected_digest=item["digest"], expected_size_bytes=size, expected_owner_uid=owner_uid) as opened:
        digest = hashlib.sha256()
        decoder = codecs.getincrementaldecoder("utf-8")("strict")
        for chunk in opened.iter_chunks():
            digest.update(chunk)
            decoder.decode(chunk)
            yield chunk
        decoder.decode(b"", final=True)
        if "sha256:" + digest.hexdigest() != item["digest"]:
            raise ValueError("preview_content_digest_changed")


def read_cas_segment_batch(
    *,
    root: Path,
    owner_uid: int,
    items: object,
    segmentation: FixedProseSegmentationV1,
) -> list[_CasSegmentPageV1]:
    """依次核验原材料；表格按完整行组取样，正文按构建片段取样，每份最多返回一页。"""
    if not isinstance(items, list) or not 1 <= len(items) <= PREVIEW_PAGE_SIZE:
        raise ValueError("preview_batch_invalid")
    store = PosixContentAddressedStore(root=root, path_policy=Sha256TwoLevelContentAddressedPathPolicyV1())
    result: list[_CasSegmentPageV1] = []
    for item in items:
        if (
            not isinstance(item, dict)
            or set(item) != {"digest", "size_bytes", "material_kind", "after_start_byte"}
            or item["material_kind"] not in {"prose", "table"}
        ):
            raise ValueError("source_segment_input_invalid")
        text = b"".join(
            _verified_material_chunks(store, owner_uid, {"digest": item["digest"], "size_bytes": item["size_bytes"]})
        ).decode("utf-8")
        segments = (
            segmentation.segment_prose(canonical_text=text)
            if item["material_kind"] == "prose"
            else segmentation.segment_table_cells(canonical_table_text=text)
        )
        # 评测采用完整结构；检索定位片段不能冒充完整行或数字事实。
        spans = (
            (table_row_scalar_ranges_v1(text) or ((0, len(text)),))
            if item["material_kind"] == "table"
            else tuple((segment.start_scalar, segment.end_scalar) for segment in segments)
        )
        boundaries = {point for span in spans for point in span}
        offsets: dict[int, int] = {}
        byte_offset = 0
        for scalar, character in enumerate(text):
            if scalar in boundaries:
                offsets[scalar] = byte_offset
            byte_offset += len(character.encode("utf-8"))
        offsets[len(text)] = byte_offset
        after = item["after_start_byte"]
        if after is not None and (type(after) is not int or not any(offsets[start] == after for start, _ in spans)):
            raise ValueError("source_segment_cursor_invalid")
        selected = [(start, end) for start, end in spans if after is None or offsets[start] >= after]
        result.append(
            _CasSegmentPageV1(
                items=[
                    _CasSegmentV1(start_byte=offsets[start], end_byte_exclusive=offsets[end], text=text[start:end])
                    for start, end in selected[:PREVIEW_PAGE_SIZE]
                ],
                next_start_byte=offsets[selected[PREVIEW_PAGE_SIZE][0]] if len(selected) > PREVIEW_PAGE_SIZE else None,
                non_retrievable_count=sum(isinstance(part, NonRetrievableStructureSegmentV1) for part in segments),
            )
        )
    if len(json.dumps(result, ensure_ascii=False).encode()) > 1024 * 1024:
        raise ValueError("source_segment_page_too_large")
    return result


@contextmanager
def open_verified_original(*, root: Path, owner_uid: int, digest: str) -> Iterator[PosixContentAddressedReadHandleV1]:
    """先核对完整原件，再从同一稳定句柄交付响应头和正文。"""
    policy = Sha256TwoLevelContentAddressedPathPolicyV1()
    location = policy.resolve(digest=digest, size_bytes=1)
    # stat 只提供长度候选；随后 open 核目录、叶子、owner、稳定句柄和完整摘要，不信任此路径读正文。
    size = root.joinpath(*location.directory_names, location.object_name).lstat().st_size
    if not 0 < size <= MAX_IMPORT_FILE_BYTES:
        raise ValueError("original_size_invalid")
    store = PosixContentAddressedStore(root=root, path_policy=policy)
    with store.open(expected_digest=digest, expected_size_bytes=size, expected_owner_uid=owner_uid) as opened:
        checksum = hashlib.sha256()
        for part in opened.iter_chunks():
            checksum.update(part)
        if "sha256:" + checksum.hexdigest() != digest:
            raise ValueError("original_digest_changed")
        yield opened


def read_stored_slice_batch(*, root: Path, owner_uid: int, items: object) -> list[_CasPreviewV1]:
    """按已构建范围读取材料并逐片核摘要，不重新运行分词器或切片算法。"""
    if (
        not isinstance(items, list)
        or len(items) != 1
        or not isinstance(items[0], dict)
        or set(items[0]) != {"digest", "size_bytes", "ranges"}
    ):
        raise ValueError("stored_slices_invalid")
    item = items[0]
    ranges = item["ranges"]
    if not isinstance(ranges, list) or len(ranges) > PREVIEW_PAGE_SIZE:
        raise ValueError("stored_slices_invalid")
    store = PosixContentAddressedStore(root=root, path_policy=Sha256TwoLevelContentAddressedPathPolicyV1())
    original = b"".join(
        _verified_material_chunks(store, owner_uid, {"digest": item["digest"], "size_bytes": item["size_bytes"]})
    )
    selected: list[tuple[int, int, str]] = []
    for span in ranges:
        if not isinstance(span, dict) or set(span) != {"start_byte", "end_byte_exclusive", "digest", "unit_kind"}:
            raise ValueError("stored_slice_invalid")
        start, end = span["start_byte"], span["end_byte_exclusive"]
        if (
            type(start) is not int
            or type(end) is not int
            or not 0 <= start < end <= len(original)
            or span["unit_kind"] not in {"prose", "table", "table_fragment"}
        ):
            raise ValueError("stored_slice_range_invalid")
        if "sha256:" + hashlib.sha256(original[start:end]).hexdigest() != span["digest"]:
            raise ValueError("stored_slice_digest_changed")
        selected.append((start, end, span["unit_kind"]))
    boundaries = {point for start, end, kind in selected if kind == "table_fragment" for point in (start, end)}
    fragments: Iterator[str] = iter(())
    if boundaries:
        decoded = original.decode("utf-8")
        offsets: dict[int, int] = {}
        byte_offset = 0
        for scalar, character in enumerate(decoded):
            if byte_offset in boundaries:
                offsets[byte_offset] = scalar
            byte_offset += len(character.encode("utf-8"))
        offsets[len(original)] = len(decoded)
        if not boundaries <= offsets.keys():
            raise ValueError("stored_slice_range_invalid")
        # 所有定位片段共用一次完整父材料解码，存储字段不能作为原表文本展示。
        fragments = iter(
            table_fragment_retrieval_texts_v1(
                decoded,
                tuple((offsets[start], offsets[end]) for start, end, kind in selected if kind == "table_fragment"),
            )
        )
    result: list[_CasPreviewV1] = []
    for start, end, kind in selected:
        if kind == "table_fragment":
            text = next(fragments)
        else:
            text = original[start:end].decode("utf-8")
            if kind == "table":
                text = readable_material_text_v1(text)
        readable = text.encode()
        truncated = len(readable) > PREVIEW_TEXT_BYTES
        text = codecs.getincrementaldecoder("utf-8")("strict").decode(
            readable[:PREVIEW_TEXT_BYTES], final=not truncated
        )
        result.append(_CasPreviewV1(text=text, truncated=truncated))
    return result


def read_material_batch(
    *,
    root: Path,
    owner_uid: int,
    request: object,
    candidate: dict[str, Any],
    model_path: Callable[[dict[str, Any]], Path],
) -> object:
    """预览、已发布切片与评测分段共用同一数据校验和分词器选择。"""
    if not isinstance(request, dict) or set(request) != {"purpose", "items"}:
        raise ValueError("material_request_invalid")
    if request["purpose"] == "preview":
        return read_cas_preview_batch(root=root, owner_uid=owner_uid, items=request["items"])
    if request["purpose"] == "stored_slices":
        return read_stored_slice_batch(root=root, owner_uid=owner_uid, items=request["items"])
    if request["purpose"] != "evaluation_segments":
        raise ValueError("material_purpose_invalid")
    from knowledge_base.adapters.query.locked_tokenizer import LockedTokenizerV1
    from knowledge_base.adapters.query.tokenizer_runtime_binding import tokenizer_binding_from_candidate_v1
    from knowledge_base.application.build.evidence_segmentation import CanonicalSafeBoundaryPolicyV1

    candidate = effective_candidate_v1(candidate)
    binding = tokenizer_binding_from_candidate_v1(candidate)
    mounts = candidate["fixed_policies"]["deployment"]["services"]["kb-import-build-worker"]["mounts"]
    mount = next(item for item in mounts if item["mount_code"] == "embedding_tokenizer_model")
    tokenizer = LockedTokenizerV1(model_root=model_path(mount), binding=binding)
    return read_cas_segment_batch(
        root=root,
        owner_uid=owner_uid,
        items=request["items"],
        segmentation=FixedProseSegmentationV1(
            tokenizer=tokenizer,
            tokenizer_identity=tokenizer.identity,
            boundary_policy=CanonicalSafeBoundaryPolicyV1(),
        ),
    )
