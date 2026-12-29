"""在独立短事务内耐久登记新 CAS 发布组，未知回执不授权物理写入。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, require_uuidv7_v1
from knowledge_base.adapters.postgres.connection import open_postgres_async_transaction_connection
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.domain.build.cas_publication import (
    CasPublicationObjectV1,
    cas_publication_collection_digest_v1,
    normalize_cas_publication_objects_v1,
    require_cas_publication_receipt_v1,
)
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.ports.imports import ImportPublicationWait


async def register_cas_publication_v1(
    *,
    publication_ref: str,
    producer: Mapping[str, object],
    objects: Sequence[CasPublicationObjectV1],
    endpoints: KnowledgeServiceEndpointsV1 | None,
) -> ImportPublicationWait | None:
    """提交整批明细并核原回执；函数退出时连接事务已经提交。

    参数:
        publication_ref（str）表示原导入 claim 或本批首个证据引用，不生成新的重试身份。
        producer（Mapping[str, object]）表示受控函数须独立核验的原生产者固定身份。
        objects（Sequence[CasPublicationObjectV1]）表示准备写入的完整候选集合。
        endpoints（KnowledgeServiceEndpointsV1 | None）表示组合根核验的数据库端点。
    """
    require_uuidv7_v1(publication_ref, field_name="publication_ref")
    normalized = normalize_cas_publication_objects_v1(objects)
    document = dict(producer) | {
        "publication_ref": publication_ref,
        "collection_digest": cas_publication_collection_digest_v1(normalized),
        "objects": [item.to_object() for item in normalized],
    }
    async with (
        open_postgres_async_transaction_connection(
            PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE,
            endpoints=endpoints,
        ) as connection,
        connection.transaction(),
        connection.cursor() as cursor,
    ):
        await cursor.execute(
            "SELECT kb_control.register_cas_publication_v1(%s::jsonb)",
            (canonical_json_bytes_v1(document).decode("utf-8"),),
        )
        row = await cursor.fetchone()
        if row is None or len(row) != 1:
            raise ValueError("cas_publication_receipt_missing")
        receipt = row[0]
    if producer["producer_kind"] == "import" and isinstance(receipt, dict):
        identity = {"publication_ref": publication_ref, "collection_digest": document["collection_digest"]}
        if receipt == {**identity, "state": "waiting_cleanup"}:
            return "waiting_cleanup"
        if receipt == {**identity, "state": "cleanup_requires_attention"}:
            return "cleanup_requires_attention"
    require_cas_publication_receipt_v1(receipt, publication_ref=publication_ref, objects=normalized)
    return None
