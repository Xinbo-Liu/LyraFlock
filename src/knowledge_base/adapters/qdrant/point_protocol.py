"""Qdrant 点身份、float32 冻结和回读核验的纯协议；写入、复用与控制工作器共用。"""

from __future__ import annotations

import json
import math
import struct
import uuid
from collections.abc import Mapping
from hashlib import sha256
from typing import Final

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.adapters.embedding_instance import installed_embedding_profile_v1
from knowledge_base.adapters.qdrant.collection_schema import QDRANT_POINT_PAYLOAD_FIELDS_V1, fixed_bm25_options_v1
from knowledge_base.domain.build.build_reuse import SealedFilePointV1
from knowledge_base.domain.build.vector_build import BuildVectorPointV1, DenseVectorV1
from knowledge_base.domain.foundation.canonical import require_sha256_v1

__all__ = ["qdrant_point_write_digest_v1", "qdrant_observed_point_write_digest_v1", "rebind_sealed_file_point_v1"]


_POINT_WRITE_ALGORITHM: Final[bytes] = b"qdrant_evidence_point_write_v2"
_PAYLOAD_FIELDS = frozenset(QDRANT_POINT_PAYLOAD_FIELDS_V1)
_VECTOR_FIELDS: Final[frozenset[str]] = frozenset({"dense", "lexical_bm25"})
_LEXICAL_MODEL: Final[str] = "qdrant/bm25"
# 固定参数只含 ASCII 键、布尔值、空值和这些有限数值；排序紧凑编码即其 RFC 8785 字节。
# 摘要与实际写入、查询共用参数来源，避免另存一份分析器配置而失配。
_LEXICAL_MODEL_AND_OPTIONS_RFC8785: Final[bytes] = json.dumps(
    {"model": _LEXICAL_MODEL, "options": fixed_bm25_options_v1()},
    sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
).encode("utf-8")
_LEXICAL_MODEL_AND_OPTIONS_DIGEST: Final[bytes] = sha256(_LEXICAL_MODEL_AND_OPTIONS_RFC8785).digest()


def _raw_digest(value: str, *, field_name: str) -> bytes:
    """把已核对摘要转换为固定 32 字节。"""

    return bytes.fromhex(require_sha256_v1(value, field_name=field_name)[7:])


def _uuid_bytes(value: str, *, field_name: str) -> bytes:
    """把领域对象已核对的 UUID 文本转换为固定 16 字节。"""

    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError):
        raise KnowledgeContractError(f"{field_name} 不是 UUID") from None
    if str(parsed) != value:
        raise KnowledgeContractError(f"{field_name} 不是规范小写 UUID")
    return parsed.bytes


def _float32_values_and_bytes(vector: DenseVectorV1) -> tuple[tuple[float, ...], bytes]:
    """按网络字节序冻结 float32，并重新核对维数、有限值和 L2 结果。"""

    if not isinstance(vector, DenseVectorV1):
        raise KnowledgeContractError("稠密向量缺少领域核对结果")
    try:
        packed = struct.pack(f"!{vector.dimension}f", *vector.values)
        values = tuple(float(item) for item in struct.unpack(f"!{vector.dimension}f", packed))
    except (OverflowError, struct.error):
        raise KnowledgeContractError("稠密向量不能表示为有限 float32") from None
    DenseVectorV1(values=values, dimension=vector.dimension)
    return values, packed


def qdrant_point_write_digest_v1(point: BuildVectorPointV1) -> str:
    """按固定二进制段计算单点写入摘要，不使用 JSON 浮点文本。

    参数:
        point（BuildVectorPointV1）表示包含稳定证据身份、稠密向量和词法特征的单个写入点。

    返回:
        str: 固定算法标识、UUID、输入摘要和 float32 字节共同计算出的 SHA-256 身份。
    """

    if not isinstance(point, BuildVectorPointV1):
        raise TypeError("点写入摘要需要 BuildVectorPointV1")
    _, dense_bytes = _float32_values_and_bytes(point.dense_vector)
    return _point_write_digest(point, dense_bytes=dense_bytes)


def _point_write_digest(point: BuildVectorPointV1, *, dense_bytes: bytes) -> str:
    """使用已核对的同一份 float32 字节形成点摘要，不再次转换来源向量。"""

    return _point_identity_digest_v1(
        point_ref=point.evidence_unit_ref,
        material_ref=point.material_ref,
        source_ref=point.source_ref,
        unit_identity_digest=point.unit_identity_digest,
        dense_input_digest=point.dense_input_digest,
        lexical_input_digest=point.lexical_input_digest,
        required_relations_digest=point.required_relations_digest,
        dense_bytes=dense_bytes,
    )


def _point_identity_digest_v1(
    *,
    point_ref: str,
    material_ref: str,
    source_ref: str,
    unit_identity_digest: str,
    dense_input_digest: str,
    lexical_input_digest: str,
    required_relations_digest: str,
    dense_bytes: bytes,
) -> str:
    """写入与独立读取共享同一固定二进制算法，禁止信任 payload 自述的摘要。"""

    body = b"".join(
        (
            _POINT_WRITE_ALGORITHM,
            _uuid_bytes(point_ref, field_name="evidence_unit_ref"),
            _uuid_bytes(material_ref, field_name="material_ref"),
            _uuid_bytes(source_ref, field_name="source_ref"),
            _raw_digest(unit_identity_digest, field_name="unit_identity_digest"),
            _raw_digest(dense_input_digest, field_name="dense_input_digest"),
            _raw_digest(lexical_input_digest, field_name="lexical_input_digest"),
            _raw_digest(
                required_relations_digest,
                field_name="required_relations_digest",
            ),
            dense_bytes,
            _LEXICAL_MODEL_AND_OPTIONS_DIGEST,
        )
    )
    return "sha256:" + sha256(body).hexdigest()


def qdrant_observed_point_write_digest_v1(actual: Mapping[str, object]) -> str:
    """从实际点的向量及固定字段身份回算写入摘要，并核验词法稀疏向量结构。

    参数:
        actual（Mapping[str, object]）表示Qdrant 独立回读的原点对象，包含真实向量、点引用及固定字段载荷。

    返回:
        str: 与实际回读点向量匹配的带算法前缀写入摘要。
    """

    _, observed_digest, _ = _observed_point(actual)
    return observed_digest


def rebind_sealed_file_point_v1(
    actual: Mapping[str, object], point: SealedFilePointV1,
) -> tuple[dict[str, object], str]:
    """从封存集合的实际向量核验原摘要，将相同向量和词法项关联到当前发布的证据。"""
    fields, observed_digest, dense_bytes = _observed_point(actual)
    if (observed_digest != point.base_digest or actual["id"] != point.base_point_ref
            or fields["material_ref"] != point.material_ref):
        raise ValueError("封存点与当前文件成员不一致")
    digest = _point_identity_digest_v1(
        point_ref=point.published_ref, material_ref=point.material_ref, source_ref=fields["source_ref"],
        unit_identity_digest=point.published_unit_digest, required_relations_digest=point.published_relations_digest,
        dense_input_digest=fields["dense_input_digest"], lexical_input_digest=fields["lexical_input_digest"],
        dense_bytes=dense_bytes,
    )
    return {"id": point.published_ref, "vector": actual["vector"], "payload": {
        **fields, "unit_identity_digest": point.published_unit_digest, "point_write_digest": digest,
        "required_relations_digest": point.published_relations_digest}}, digest


def _observed_point(actual: Mapping[str, object]) -> tuple[dict[str, str], str, bytes]:
    """核验实际载荷、稀疏项与稠密向量，返回同一份已核对的 float32 字节供身份计算。"""
    payload = _object(actual.get("payload"), field_name="observed.payload")
    vectors = _object(actual.get("vector"), field_name="observed.vector")
    point_ref = actual.get("id")
    if not isinstance(point_ref, str) or set(payload) != _PAYLOAD_FIELDS or set(vectors) != _VECTOR_FIELDS:
        raise ValueError("独立点回读字段不完整")
    fields: dict[str, str] = {}
    for key in _PAYLOAD_FIELDS:
        value = payload[key]
        if not isinstance(value, str):
            raise ValueError("独立点回读身份不是文本")
        fields[key] = value
    dense_bytes = _finite_float32_bytes(
        vectors["dense"],
        field_name="observed.vector.dense",
        expected_length=installed_embedding_profile_v1().dimension,
    )
    _require_sparse_vector_v1(vectors["lexical_bm25"])
    observed_digest = _point_identity_digest_v1(
        point_ref=point_ref,
        material_ref=fields["material_ref"],
        source_ref=fields["source_ref"],
        unit_identity_digest=fields["unit_identity_digest"],
        dense_input_digest=fields["dense_input_digest"],
        lexical_input_digest=fields["lexical_input_digest"],
        required_relations_digest=fields["required_relations_digest"],
        dense_bytes=dense_bytes,
    )
    if observed_digest != fields["point_write_digest"]:
        raise ValueError("独立点回读的实际向量与写入摘要不同")
    return fields, observed_digest, dense_bytes


def _require_sparse_vector_v1(value: object) -> None:
    """核对词法回读；无可索引词项时两列均为空，仍保留原点的稠密向量与身份检查。"""
    sparse = _object(value, field_name="readback.vector.lexical_bm25")
    indices = sparse.get("indices")
    if (
        set(sparse) != {"indices", "values"}
        or not isinstance(indices, list)
        or len(indices) > 512
        or any(type(item) is not int or not 0 <= item <= 0xFFFFFFFF for item in indices)
        or any(left >= right for left, right in zip(indices, indices[1:], strict=False))
    ):
        raise ValueError("点回读词法结构无效")
    _finite_float32_bytes(sparse["values"], field_name="readback.sparse.values", expected_length=len(indices))


def _finite_float32_bytes(
    value: object,
    *,
    field_name: str,
    expected_length: int,
) -> bytes:
    """把实际 JSON 数组一次编码为承诺使用的大端 float32，逐值核实类型和有限性。"""
    if not isinstance(value, list) or len(value) != expected_length or expected_length < 0:
        raise ValueError(f"{field_name} 长度不一致")
    if any(isinstance(item, bool) or not isinstance(item, int | float) for item in value):
        raise ValueError(f"{field_name} 包含非数值")
    layout = f"!{expected_length}f"
    try:
        encoded = struct.pack(layout, *value)
    except (OverflowError, struct.error):
        raise ValueError(f"{field_name} 包含不能表示为 float32 的数值") from None
    if not all(map(math.isfinite, struct.unpack(layout, encoded))):
        raise ValueError(f"{field_name} 包含非有限 float32")
    return encoded


def _object(value: object, *, field_name: str) -> Mapping[str, object]:
    """要求响应节点是字符串键 JSON 对象。"""

    if not isinstance(value, dict):
        raise ValueError(f"{field_name} 必须为 JSON 对象")
    result: dict[str, object] = {}
    for key, nested in value.items():
        if not isinstance(key, str):
            raise ValueError(f"{field_name} 必须为 JSON 对象")
        result[key] = nested
    return result
