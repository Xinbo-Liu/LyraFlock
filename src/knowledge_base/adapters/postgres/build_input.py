"""经构建任务的固定读取动作分页取得当前索引输入。"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.adapters.postgres.connection import (
    open_postgres_async_transaction_connection,
)
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.domain.build.build_input import (
    BuildInputBindingV1,
    BuildInputMaterialV1,
    BuildInputPageV1,
)
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1

__all__ = ["PostgresBuildInputError", "PostgresBuildInputReader"]

_PAGE_SIZE = 256
_SET_READ_SNAPSHOT = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
_SELECT_BUILD_INPUT = """
SELECT source_snapshot_ref, build_input_digest, built_access_revision,
       operation_accepted_at, input_knowledge_version_ref, material_ref, source_ref,
       source_version_ref, source_version_digest, rights_effective_at,
       rights_expires_at, business_effective_at, business_timezone, source_label,
       version_label, classification_ref, canonical_document_ref,
       content_object_ref, canonical_digest, canonical_size_bytes, material_kind,
       stable_locator_ref, material_content_digest, material_derivation_digest,
       material_metadata, acl_policy_ref, acl_policy_version
  FROM kb_control.claim_build_attempt(
      'read_build_input_page', %s::uuid, NULL::uuid, %s::uuid, %s::uuid,
      NULL::bigint, %s::uuid
  )
"""


class PostgresBuildInputError(RuntimeError):
    """索引构建输入请求、数据库读取或固定返回合同不合法。"""


class PostgresBuildInputReader:
    """使用导入与构建角色调用构建任务函数的强类型分页动作。"""

    def __init__(self, *, endpoints: KnowledgeServiceEndpointsV1) -> None:
        """绑定父构建任务已核验的闭集数据库服务端点。

        参数:
            endpoints（KnowledgeServiceEndpointsV1）表示生产或隔离联调 profile 唯一解析出的服务地址。
        """

        if not isinstance(endpoints, KnowledgeServiceEndpointsV1):
            raise TypeError("knowledge service endpoints invalid")
        self._endpoints = endpoints

    async def read_page(
        self,
        *,
        operation_ref: str,
        attempt_ref: str,
        worker_start_ref: str,
        after_material_ref: str | None = None,
    ) -> BuildInputPageV1 | None:
        """读取最多 256 项并拒绝列数、绑定、顺序或时间关系变化。

        参数:
            operation_ref（str）表示创建本次索引构建的数据库操作 UUIDv7。
            attempt_ref（str）表示当前构建尝试的 UUIDv7。
            worker_start_ref（str）表示已经领取该尝试的工作器启动 UUIDv7。
            after_material_ref（str | None）表示上一页末材料引用；首个页面为空。

        返回:
            BuildInputPageV1 | None: 固定绑定与最多 256 个有序材料组成的页面；没有后续材料时为空。
        """

        try:
            _require_uuidv7(operation_ref)
            _require_uuidv7(attempt_ref)
            _require_uuidv7(worker_start_ref)
            if after_material_ref is not None:
                _require_uuidv7(after_material_ref)
        except (KnowledgeContractError, TypeError, ValueError):
            raise PostgresBuildInputError("build_input_request_invalid") from None

        try:
            async with (
                open_postgres_async_transaction_connection(
                    PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE,
                    endpoints=self._endpoints,
                ) as connection,
                connection.transaction(),
                connection.cursor() as cursor,
            ):
                await cursor.execute(_SET_READ_SNAPSHOT)
                await cursor.execute(
                    _SELECT_BUILD_INPUT,
                    (operation_ref, attempt_ref, worker_start_ref, after_material_ref),
                )
                rows: list[Sequence[object]] = []
                while len(rows) <= _PAGE_SIZE:
                    row = await cursor.fetchone()
                    if row is None:
                        break
                    rows.append(row)
        except Exception:
            raise PostgresBuildInputError("build_input_read_failed") from None

        if not rows:
            return None
        if len(rows) > _PAGE_SIZE:
            raise PostgresBuildInputError("build_input_read_failed")
        try:
            return _page_from_rows(rows)
        except Exception:
            raise PostgresBuildInputError("build_input_read_failed") from None


def _page_from_rows(rows: Sequence[Sequence[object]]) -> BuildInputPageV1:
    """严格把同一数据库页转换为固定绑定和有序材料。"""

    binding: BuildInputBindingV1 | None = None
    materials: list[BuildInputMaterialV1] = []
    for row in rows:
        if len(row) != 27:
            raise KnowledgeContractError("索引构建输入必须为 27 列")
        row_binding = BuildInputBindingV1(
            source_snapshot_ref=_text(row[0]),
            build_input_digest=_bytes(row[1]),
            built_access_revision=_int(row[2]),
            operation_accepted_at=_datetime(row[3]),
            knowledge_version_ref=_uuid_text(row[4]),
        )
        if binding is None:
            binding = row_binding
        elif row_binding != binding:
            raise KnowledgeContractError("索引构建输入页的固定绑定发生变化")
        materials.append(
            BuildInputMaterialV1(
                material_ref=_uuid_text(row[5]),
                source_ref=_uuid_text(row[6]),
                source_version_ref=_uuid_text(row[7]),
                source_version_digest=_bytes(row[8]),
                rights_effective_at=_datetime(row[9]),
                rights_expires_at=None if row[10] is None else _datetime(row[10]),
                business_effective_at=None if row[11] is None else _datetime(row[11]),
                business_timezone=_text(row[12]),
                source_label=_text(row[13]),
                version_label=_text(row[14]),
                classification_ref=_text(row[15]),
                canonical_document_ref=_uuid_text(row[16]),
                content_object_ref=_text(row[17]),
                canonical_digest=_bytes(row[18]),
                canonical_size_bytes=_int(row[19]),
                material_kind=_text(row[20]),
                stable_locator_ref=_text(row[21]),
                material_content_digest=_bytes(row[22]),
                material_derivation_digest=_bytes(row[23]),
                material_metadata=_mapping(row[24]),
                acl_policy_ref=_uuid_text(row[25]),
                acl_policy_version=_int(row[26]),
            )
        )
    if binding is None:
        raise KnowledgeContractError("索引构建输入页为空")
    next_ref = materials[-1].material_ref if len(materials) == _PAGE_SIZE else None
    return BuildInputPageV1(binding=binding, materials=materials, next_after_material_ref=next_ref)


def _require_uuidv7(value: object) -> None:
    """拒绝非规范小写 UUIDv7 调用参数。"""

    if not isinstance(value, str):
        raise KnowledgeContractError("UUIDv7 参数必须为文本")
    parsed = uuid.UUID(value)
    if parsed.version != 7 or parsed.variant != uuid.RFC_4122 or str(parsed) != value:
        raise KnowledgeContractError("UUIDv7 参数不规范")


def _uuid_text(value: object) -> str:
    """把 psycopg UUID 值恢复为领域文本。"""

    if not isinstance(value, uuid.UUID):
        raise KnowledgeContractError("数据库 UUID 列类型不合法")
    return str(value)


def _bytes(value: object) -> bytes:
    """只接受 psycopg 为 bytea 返回的不可变字节。"""

    if not isinstance(value, bytes):
        raise KnowledgeContractError("数据库 bytea 列类型不合法")
    return value


def _int(value: object) -> int:
    """只接受非布尔整数。"""

    if type(value) is not int:
        raise KnowledgeContractError("数据库整数列类型不合法")
    return value


def _datetime(value: object) -> datetime:
    """只接受 psycopg 时间列返回值。"""

    if not isinstance(value, datetime):
        raise KnowledgeContractError("数据库时间列类型不合法")
    return value


def _text(value: object) -> str:
    """只接受 PostgreSQL 文本列返回值。"""

    if not isinstance(value, str):
        raise KnowledgeContractError("数据库文本列类型不合法")
    return value


def _mapping(value: object) -> Mapping[str, object]:
    """只接受 JSONB 对象并保留其固定字段类型。"""

    if not isinstance(value, Mapping):
        raise KnowledgeContractError("数据库 JSONB 列类型不合法")
    result: dict[str, object] = {}
    for key, nested in value.items():
        if not isinstance(key, str):
            raise KnowledgeContractError("数据库 JSONB 列类型不合法")
        result[key] = nested
    return result
