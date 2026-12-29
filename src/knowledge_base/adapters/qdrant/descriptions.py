"""发布 Qdrant 集合级中文说明；说明不进入点 payload、向量模式或内容摘要。"""

from __future__ import annotations

from collections.abc import Callable
from functools import cache, lru_cache
from importlib.resources import files

from agent_contracts.deployment.storage.descriptions import (
    DATABASE_DESCRIPTION_RESOURCES,
    DescriptionCatalog,
    description_digest,
    parse_description_catalog,
)
from knowledge_base.adapters.qdrant.collection_schema import (
    QDRANT_PAYLOAD_INDEX_FIELDS_V1,
    expected_collection_schema_v1,
    expected_credential_collection_schema_v1,
    read_collection_schema_v1,
)
from knowledge_base.adapters.qdrant.control_client import QdrantControlClientV1, QdrantControlError
from knowledge_base.domain.foundation.collection_identity import (
    CREDENTIAL_COLLECTION,
    RETRIEVAL_COLLECTION,
    CollectionKind,
)

METADATA_PREFIX = "lyraflock.database_descriptions."
METADATA_KEY = METADATA_PREFIX + "v1"


class QdrantDescriptionStructureDrift(ValueError):
    """有效观察已经证明集合结构偏离当前模板，不能发布说明。"""


@lru_cache(maxsize=1)
def qdrant_descriptions() -> DescriptionCatalog:
    """每个进程只解析一次随包交付的不可变语义资源。"""
    resource = DATABASE_DESCRIPTION_RESOURCES["qdrant"]
    return parse_description_catalog(files(resource.package).joinpath(resource.filename).read_bytes(), store="qdrant")


def collection_description_metadata(kind: CollectionKind) -> dict[str, object]:
    """创建新集合时交付所属模板的说明，保留与机器模式身份的分离。"""
    catalog = qdrant_descriptions()
    objects = tuple(item for item in catalog.objects if item.identity == kind or item.identity.startswith(kind + "."))
    return {METADATA_KEY: {
        "kind": kind,
        "description_digest": description_digest(objects),
        "objects": [item.to_document() for item in objects],
    }}


def collection_description_patch(
    existing: dict[str, object], kind: CollectionKind, *,
    metadata_for: Callable[[CollectionKind], dict[str, object]] = collection_description_metadata,
) -> dict[str, object]:
    """对照所属模板生成逐键补丁，清理本项目的旧键并保留其他元数据。批量同步按集合类型复用模板。"""
    expected = metadata_for(kind)
    patch = {
        key: value for key, value in expected.items() if existing.get(key) != value
    }
    patch.update({key: None for key in existing if key.startswith(METADATA_PREFIX) and key not in expected})
    return patch


def _collection_facts(document: object, kind: CollectionKind) -> tuple[dict[str, object], dict[str, object]]:
    """分离原生说明与结构；凭据集合只有控制点，不允许出现向量或 payload 索引。"""
    if not isinstance(document, dict) or document.get("status") != "ok":
        raise ValueError("集合详情无法核验")
    result = document.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("config"), dict):
        raise ValueError("集合配置无法核验")
    config = result["config"]
    metadata = config.get("metadata")
    if metadata is None:
        metadata = {}
    if not isinstance(metadata, dict):
        raise ValueError("集合 metadata 不是对象")
    if kind == "retrieval":
        schema = read_collection_schema_v1(document)
        expected = expected_collection_schema_v1()
        vectors, sparse_vectors = expected["vectors"], expected["sparse_vectors"]
        if not isinstance(vectors, dict) or not isinstance(sparse_vectors, dict):
            raise ValueError("固定集合模板格式无效")
        params = config["params"]
        if (schema != expected
                or set(params["vectors"]) != set(vectors) or set(params["sparse_vectors"]) != set(sparse_vectors)
                or set(result.get("payload_schema", {})) != set(QDRANT_PAYLOAD_INDEX_FIELDS_V1)):
            raise QdrantDescriptionStructureDrift("检索集合结构漂移")
    else:
        params = config.get("params")
        if not isinstance(params, dict):
            raise ValueError("凭据集合配置无法核验")
        schema = {"vectors": params.get("vectors"),
                  "sparse_vectors": {} if params.get("sparse_vectors") is None else params["sparse_vectors"],
                  "payload_schema": result.get("payload_schema")}
        if schema != expected_credential_collection_schema_v1():
            raise QdrantDescriptionStructureDrift("凭据集合结构漂移")
    return metadata, schema


def sync_qdrant_descriptions(
    client: QdrantControlClientV1, registered: dict[str, CollectionKind], *,
    required: frozenset[str], apply: bool = False,
) -> dict[str, object]:
    """只维护权威登记且实际存在的集合；中断时返回完成项及待重试项，不创建集合。

    所有目标先完成结构预检，再逐集合更新并回读。PATCH 只包含本项目差异键，其他 metadata
    保持原值；无需读取业务点或重建索引。调用方负责以 PostgreSQL 当前结构和登记记录证明归属。
    """
    if not required <= registered.keys():
        raise ValueError("登记集合身份无效")
    for name, kind in registered.items():
        if kind == "retrieval":
            pattern = RETRIEVAL_COLLECTION
        elif kind == "credentials":
            pattern = CREDENTIAL_COLLECTION
        else:
            raise ValueError("database_description_collection_kind_invalid")
        if pattern.fullmatch(name) is None:
            raise ValueError("登记集合身份无效")
    _, inventory = client.request("GET", "/collections")
    if not isinstance(inventory, dict) or not isinstance(inventory.get("result"), dict):
        raise QdrantControlError("集合目录无法核验")
    rows = inventory["result"].get("collections")
    if not isinstance(rows, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("name"), str) for row in rows
    ):
        raise QdrantControlError("集合目录无法核验")
    present = {row["name"] for row in rows}
    targets = sorted(present & registered.keys())
    absent = sorted(registered.keys() - present)
    absent_required = sorted(required - present)
    records: list[dict[str, object]] = [
        {"identity": name, "kind": registered[name], "status": "not_verified", "structure_status": "not_verified",
         "reason": "活动知识版本必需的集合缺席"}
        for name in absent_required
    ]
    metadata_for = cache(collection_description_metadata)
    changes: dict[str, tuple[dict[str, object], dict[str, object], dict[str, object]]] = {}
    for name in targets:
        try:
            _, document = client.request("GET", f"/collections/{name}")
            metadata, schema = _collection_facts(document, registered[name])
            patch = collection_description_patch(metadata, registered[name], metadata_for=metadata_for)
        except (QdrantControlError, ValueError) as error:
            records.append({
                "identity": name, "status": "not_verified", "reason": str(error),
                "structure_status": "structure_drift" if isinstance(error, QdrantDescriptionStructureDrift)
                else "not_verified",
            })
            continue
        if patch:
            changes[name] = metadata, schema, patch
        records.append({
            "identity": name, "kind": registered[name], "structure_status": "current",
            "status": "different" if patch else "current", "changed_keys": sorted(patch),
            "structure": schema, "metadata_before": metadata,
        })
    if apply and all(record["status"] != "not_verified" for record in records):
        for record in records:
            if record["status"] != "different":
                continue
            name = str(record["identity"])
            metadata, schema, patch = changes[name]
            try:
                client.request("PATCH", f"/collections/{name}", body={"metadata": patch})
                _, document = client.request("GET", f"/collections/{name}")
                after, after_schema = _collection_facts(document, registered[name])
                unrelated_before = {
                    key: value for key, value in metadata.items() if not key.startswith(METADATA_PREFIX)
                }
                unrelated_after = {key: value for key, value in after.items() if not key.startswith(METADATA_PREFIX)}
                if (collection_description_patch(after, registered[name], metadata_for=metadata_for)
                        or after_schema != schema or unrelated_before != unrelated_after):
                    raise ValueError("集合说明回读或保留元数据不一致")
            except (QdrantControlError, ValueError) as error:
                record.update(status="not_verified", reason=str(error))
                break
            record["status"] = "applied"
    applied = [str(record["identity"]) for record in records if record["status"] == "applied"]
    pending = sorted(str(record["identity"]) for record in records if record["status"] in {"not_verified", "different"})
    verified = sorted(str(record["identity"]) for record in records if record["status"] != "not_verified")
    return {
        "store": "qdrant", "description_digest": qdrant_descriptions().digest,
        "status": "incomplete" if len(verified) != len(records) else "different" if pending else "current",
        "applied_count": len(applied), "completed": applied,
        "pending": pending,
        "registered_count": len(registered), "registered_collections": sorted(registered),
        "required_count": len(required), "required_collections": sorted(required),
        "verified_count": len(verified), "verified_collections": verified,
        "absent_count": len(absent), "absent_registered": absent, "absent_required": absent_required,
        "unowned_collections": sorted(present - registered.keys()), "collections": records,
    }
