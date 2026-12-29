"""在本地读取 Qdrant 集合的冻结字段并给出批准模式，供网络适配器与任务控制使用。"""

from __future__ import annotations

from collections.abc import Mapping

from knowledge_base.adapters.embedding_instance import installed_embedding_profile_v1
from knowledge_base.adapters.embedding_profile import EmbeddingProfileV1

QDRANT_POINT_PAYLOAD_FIELDS_V1 = (
    "material_ref", "source_ref", "unit_identity_digest", "dense_input_digest",
    "lexical_input_digest", "required_relations_digest", "point_write_digest",
)
QDRANT_PAYLOAD_INDEX_FIELDS_V1 = ("material_ref", "source_ref")
QDRANT_CREDENTIAL_PAYLOAD_FIELDS_V1 = frozenset({"credential_ref", "attempt_ref", "state"})


def expected_credential_collection_schema_v1() -> dict[str, object]:
    """凭据标记只保存控制点，不建立向量或 payload 索引；创建与核验共用此模式。"""
    return {"vectors": {}, "sparse_vectors": {}, "payload_schema": {}}


def expected_collection_schema_v1(profile: EmbeddingProfileV1 | None = None) -> dict[str, object]:
    """返回独立持有的批准模式，供创建、控制观察和构建写入共同使用。

    原生 qdrant/bm25 的文档向量不包含逆文档频率；集合必须显式启用 idf 修饰，
    才能在查询时形成既有 BM25 方案要求的评分。该参数不是现场可调开关。

    返回:
        dict[str, object]: 冻结的稠密、稀疏、索引和量化字段；每次调用均不共享可变容器。
    """

    profile = profile or installed_embedding_profile_v1()
    return {
        "vectors": {"dense": {"size": profile.dimension, "distance": profile.distance, "datatype": "float32"}},
        "sparse_vectors": {"lexical_bm25": {"modifier": "idf"}},
        "hnsw_config": {"m": 16, "ef_construct": 100, "full_scan_threshold": 10000},
        "quantization_config": None,
        "payload_schema": {name: {"data_type": "keyword"} for name in QDRANT_PAYLOAD_INDEX_FIELDS_V1},
    }


def read_collection_schema_v1(document: object) -> dict[str, object]:
    """从成功响应提取真实配置，拒绝缺失字段和伪整数，但不把不匹配值替换成批准值。

    稠密向量的非空 HNSW 局部字段覆盖集合默认值，量化配置非空时同样优先；
    未声明或 null 的局部字段继承默认值。非等值覆盖保留在稠密模式中，不能遮蔽
    集合默认值不符；省略与等值覆盖仍形成当前批准摘要。多向量配置为 null 或省略时
    仍是单向量；非空配置必须保留实际比较器，不能与批准的单向量模式形成相同摘要。
    稀疏向量的 modifier 参与模式身份；省略或 null 表示未启用 IDF，必须保留负向观察，
    不能回填批准值。未启用的集合不能通过构建写入前的模式检查。

    参数:
        document（object）表示客户端已完成容量与 JSON 解码限制的集合详情响应。

    返回:
        dict[str, object]: 可按同一批准模式比较的观察值；运行计数和优化器状态不参与。

    异常:
        ValueError: 响应状态、必需对象或字段类型无法形成可信观察时抛出。
    """

    root = _object(document, label="response")
    if _text(root, "status") != "ok":
        raise ValueError("Qdrant 集合响应状态不是 ok")
    result = _object(root.get("result"), label="result")
    config = _object(result.get("config"), label="config")
    params = _object(config.get("params"), label="params")
    vectors = _object(params.get("vectors"), label="vectors")
    dense = _object(vectors.get("dense"), label="vectors.dense")
    sparse = _object(params.get("sparse_vectors"), label="sparse_vectors")
    lexical = _object(sparse.get("lexical_bm25"), label="sparse_vectors.lexical_bm25")
    modifier = None if lexical.get("modifier") is None else _text(lexical, "modifier")
    hnsw = _object(config.get("hnsw_config"), label="hnsw_config")
    if "quantization_config" not in config:
        raise ValueError("Qdrant 集合缺少量化配置观察")
    quantization = config["quantization_config"]
    if quantization is not None:
        quantization = _object(quantization, label="quantization_config")
    dense_schema: dict[str, object] = {
        "size": _integer(dense, "size"),
        "distance": _text(dense, "distance"),
        "datatype": _text(dense, "datatype"),
    }
    multivector = dense.get("multivector_config")
    if multivector is not None:
        configuration = _object(multivector, label="vectors.dense.multivector_config")
        dense_schema["multivector_config"] = {"comparator": _text(configuration, "comparator")}
    dense_quantization = dense.get("quantization_config")
    if dense_quantization is not None:
        override = _object(dense_quantization, label="vectors.dense.quantization_config")
        if override != quantization:
            dense_schema["quantization_config"] = override
    observed_hnsw = {field: _integer(hnsw, field) for field in ("m", "ef_construct", "full_scan_threshold")}
    effective_hnsw = dict(observed_hnsw)
    dense_hnsw = dense.get("hnsw_config")
    if dense_hnsw is not None:
        overrides = _object(dense_hnsw, label="vectors.dense.hnsw_config")
        for field in effective_hnsw:
            if overrides.get(field) is not None:
                effective_hnsw[field] = _integer(overrides, field)
        if effective_hnsw != observed_hnsw:
            dense_schema["hnsw_config"] = effective_hnsw
    payload = _object(result.get("payload_schema"), label="payload_schema")
    indexes = {name: {"data_type": _text(_object(payload.get(name), label=f"payload_schema.{name}"), "data_type")}
               for name in QDRANT_PAYLOAD_INDEX_FIELDS_V1}
    return {
        "vectors": {"dense": dense_schema},
        "sparse_vectors": {"lexical_bm25": {"modifier": modifier}},
        "hnsw_config": observed_hnsw,
        "quantization_config": quantization,
        "payload_schema": indexes,
    }


def _object(value: object, *, label: str) -> Mapping[str, object]:
    """要求响应节点是字符串键 JSON 对象，不把空缺或数组视为对象。"""

    if not isinstance(value, dict):
        raise ValueError(f"Qdrant {label} 必须为 JSON 对象")
    result: dict[str, object] = {}
    for key, nested in value.items():
        if not isinstance(key, str):
            raise ValueError(f"Qdrant {label} 必须为字符串键对象")
        result[key] = nested
    return result


def _integer(node: Mapping[str, object], field: str) -> int:
    """保留实际整数值，拒绝与整数比较相等的浮点数和布尔数。"""

    value = node.get(field)
    if type(value) is not int:
        raise ValueError(f"Qdrant {field} 必须为整数")
    return value


def _text(node: Mapping[str, object], field: str) -> str:
    """保留实际文本值，不对未知枚举值自动回退或改写。"""

    value = node.get(field)
    if type(value) is not str:
        raise ValueError(f"Qdrant {field} 必须为文本")
    return value


def fixed_bm25_options_v1() -> dict[str, object]:
    """返回每个 Document 都独立持有的固定 BM25 选项。

    多语言分词后按英文 Snowball 规则归并词形，使英文屈折变化能匹配同一词干；
    中文和数字令牌保持原形。文档写入与查询必须使用同一配置。

    返回:
        dict[str, object]: 本次调用独立持有的固定 BM25 参数对象。
    """

    return {
        "k": 1.2,
        "b": 0.75,
        "avg_len": 256,
        "tokenizer": "multilingual",
        "language": None,
        "lowercase": True,
        "ascii_folding": False,
        "stopwords": {"languages": [], "custom": []},
        "stemmer": {"type": "snowball", "language": "english"},
        "min_token_len": None,
        "max_token_len": None,
    }
