"""知识 PostgreSQL 回归共享的合成目录夹具及真实控制函数调用，不提供测试用例。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from tests.integration.knowledge_base.storage.postgres_integration_support import _Pg18Harness


@dataclass(frozen=True, slots=True)
class _RegisteredSpace:
    """记录由管理函数真实写入、并将在 fixture 退出时删除的测试空间。"""

    operation_ref: str
    space_ref: str
    organization_context_ref: str | None
    request_digest: bytes


def _uuid7(sequence: int) -> str:
    """生成满足数据库 UUIDv7 检查且逐次稳定的测试引用。"""

    return f"0190c000-0000-7000-8000-{sequence:012x}"


def _digest(label: str) -> bytes:
    """生成固定 32 字节请求摘要。"""

    return hashlib.sha256(label.encode("ascii")).digest()


def _optional_bytes(value: object) -> bytes | None:
    """把真实驱动返回的 bytea 缓冲区规范化为不可变字节。"""

    if value is None:
        return None
    assert isinstance(value, bytes | bytearray | memoryview)
    return bytes(value)


def _apply_command(
    cursor: Any,
    *,
    operation_ref: str,
    space_ref: str | None,
    command_type: str,
    request_digest: bytes,
    expected_access_revision: int | None,
    payload: Mapping[str, object],
    build_request_canonical_bytes: bytes | None = None,
    vector_profile_digest: bytes | None = None,
    authority: Mapping[str, object] | None = None,
) -> Sequence[object]:
    """调用强类型管理动作并返回固定六列操作结果。"""

    cursor.execute(
        """
        SELECT operation_ref, state, result_digest, failure_code, accepted_at, completed_at
          FROM kb_control.apply_administrative_command_v1(
              'apply_command', %s::uuid, %s::uuid, %s::text, %s::bytea,
              10020::bigint, %s::bigint, %s::jsonb,
              NULL::jsonb, NULL::bytea, NULL::bytea, NULL::bytea, %s::bytea, %s::bytea, %s::jsonb
          )
        """,
        (
            operation_ref,
            space_ref,
            command_type,
            request_digest,
            expected_access_revision,
            json.dumps(payload, separators=(",", ":"), sort_keys=True),
            build_request_canonical_bytes,
            vector_profile_digest,
            None if authority is None else json.dumps(authority),
        ),
    )
    row = cursor.fetchone()
    assert row is not None and len(row) == 6
    return (
        str(row[0]),
        str(row[1]),
        _optional_bytes(row[2]),
        None if row[3] is None else str(row[3]),
        row[4],
        row[5],
    )


type _OperationStatusRow = tuple[
    str,
    str | None,
    str,
    str,
    bytes | None,
    str | None,
    datetime,
    datetime | None,
    Mapping[str, object],
    datetime,
]


def _read_operation(cursor: Any, operation_ref: str) -> _OperationStatusRow:
    """经管理角色唯一公开读取函数取回完整操作状态，并在 helper 边界收窄驱动类型。"""

    cursor.execute(
        """
        SELECT operation_ref, space_ref, command_type, state, result_digest,
               failure_code, accepted_at, completed_at, status_detail, observed_at
          FROM kb_control.read_operation_status_v1(%s::uuid)
        """,
        (operation_ref,),
    )
    row = cursor.fetchone()
    assert row is not None and len(row) == 10
    # 故障注入替身：psycopg 行对象只在此 helper 边界按固定十字段序列收窄。
    raw = cast(Sequence[object], row)
    accepted_at, completed_at, status_detail, observed_at = raw[6], raw[7], raw[8], raw[9]
    assert isinstance(accepted_at, datetime)
    assert completed_at is None or isinstance(completed_at, datetime)
    assert isinstance(status_detail, Mapping)
    assert isinstance(observed_at, datetime)
    return (
        str(raw[0]),
        None if raw[1] is None else str(raw[1]),
        str(raw[2]),
        str(raw[3]),
        _optional_bytes(raw[4]),
        None if raw[5] is None else str(raw[5]),
        accepted_at,
        completed_at,
        status_detail,
        observed_at,
    )


def _register_space(
    cursor: Any,
    *,
    operation_ref: str,
    audience_kind: str,
    organization_context_ref: str | None,
    request_digest: bytes,
) -> _RegisteredSpace:
    """只经管理函数登记空间，并读回数据库生成的空间引用。"""

    result = _apply_command(
        cursor,
        operation_ref=operation_ref,
        space_ref=None,
        command_type="space.register.v1",
        request_digest=request_digest,
        expected_access_revision=None,
        payload={
            "audience_kind": audience_kind,
            "organization_context_ref": organization_context_ref,
            "use_context": "general_assistance",
        },
    )
    assert tuple(result[0:4]) == (operation_ref, "succeeded", request_digest, None)
    status = _read_operation(cursor, operation_ref)
    assert status[1] is not None
    return _RegisteredSpace(
        operation_ref=operation_ref,
        space_ref=str(status[1]),
        organization_context_ref=organization_context_ref,
        request_digest=request_digest,
    )


def _delete_publications(cursor: Any, space_ref: str) -> None:
    """仅在测试回收阶段删除指定空间的发布闭包，不用于推进或验证运行状态。"""
    for statement in (
        "DELETE FROM kb_control.publication_action WHERE publication_ref IN "
        "(SELECT publication_ref FROM kb_control.space_publication WHERE space_ref=%s)",
        "DELETE FROM kb_control.publication_step WHERE publication_ref IN "
        "(SELECT publication_ref FROM kb_control.space_publication WHERE space_ref=%s)",
        "DELETE FROM kb_control.publication_confirmation WHERE publication_ref IN "
        "(SELECT publication_ref FROM kb_control.space_publication WHERE space_ref=%s)",
        "DELETE FROM kb_control.space_publication WHERE space_ref=%s",
        "DELETE FROM kb_control.publication_draft WHERE space_ref=%s",
        "DELETE FROM kb_control.publication_policy WHERE space_ref=%s",
    ):
        cursor.execute(statement, (space_ref,))


def _delete_registered_space(pg18: _Pg18Harness, operation_ref: str) -> None:
    """只删除本测试登记操作拥有的空间闭包，不扫描或改写其他空间。"""

    with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL DEFERRED")
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "SELECT space_ref FROM kb_control.operation WHERE operation_ref = %s::uuid",
            (operation_ref,),
        )
        row = cursor.fetchone()
        if row is None or row[0] is None:
            cursor.execute(
                "DELETE FROM kb_control.operation WHERE operation_ref = %s::uuid",
                (operation_ref,),
            )
            cursor.execute("RESET ROLE")
            return
        space_ref = str(row[0])
        _delete_publications(cursor, space_ref)
        # 仅测试 teardown 回收不可变审计行；事务持有表锁且恢复具名触发器，验证链始终启用它们。
        cursor.execute("ALTER TABLE kb_control.cas_publication DISABLE TRIGGER cas_publication_identity_immutable")
        cursor.execute("ALTER TABLE kb_control.cas_publication_object DISABLE TRIGGER cas_publication_object_immutable")
        cursor.execute("DELETE FROM kb_control.cas_publication_object WHERE space_ref=%s", (space_ref,))
        cursor.execute("DELETE FROM kb_control.cas_publication WHERE space_ref=%s", (space_ref,))
        cursor.execute("ALTER TABLE kb_control.cas_publication ENABLE TRIGGER cas_publication_identity_immutable")
        cursor.execute("ALTER TABLE kb_control.cas_publication_object ENABLE TRIGGER cas_publication_object_immutable")
        for statement in (
            "DELETE FROM kb_control.cas_object_lifecycle WHERE space_ref = %s::uuid",
            "DELETE FROM kb_control.deletion_obligation WHERE space_ref = %s::uuid",
            "DELETE FROM kb_control.outbox WHERE space_ref = %s::uuid",
            "DELETE FROM kb_control.access_change WHERE space_ref = %s::uuid",
            "DELETE FROM kb_control.acl_policy WHERE space_ref = %s::uuid",
            "DELETE FROM kb_control.build_attempt WHERE space_ref = %s::uuid",
            "DELETE FROM kb_control.knowledge_version WHERE space_ref = %s::uuid",
        ):
            cursor.execute(statement, (space_ref,))
        cursor.execute(
            "DELETE FROM kb_control.operation WHERE space_ref = %s::uuid",
            (space_ref,),
        )
        cursor.execute(
            "DELETE FROM kb_control.space_registry WHERE space_ref = %s::uuid",
            (space_ref,),
        )
        cursor.execute("RESET ROLE")


def _insert_deletion_document(cursor: Any, space: _RegisteredSpace) -> tuple[str, str]:
    """在当前事务写入合法目录行，明确区分原文件、规范正文与规范清单摘要。"""

    values = {
        "space": space.space_ref,
        "operation": space.operation_ref,
        "source": _uuid7(100),
        "version": _uuid7(101),
        "package": _uuid7(102),
        "object": _uuid7(103),
        "parse": _uuid7(104),
        "document": _uuid7(105),
        "scan": _uuid7(106),
        "lineage": _uuid7(107),
        "policy": _uuid7(108),
        "raw_digest": _digest("original-file"),
        "text_digest": _digest("canonical-text"),
        "manifest_digest": _digest("canonical-manifest"),
    }
    cursor.execute("SET LOCAL ROLE kb_control_owner")
    cursor.execute(
        "INSERT INTO kb_control.acl_policy(schema_version,space_ref,acl_policy_ref,policy_version,policy_kind,"
        "effective_at,canonical_digest) VALUES(1,%(space)s::uuid,%(policy)s::uuid,1,'space_authenticated',"
        "'2020-01-01T00:00:00Z',%(manifest_digest)s)",
        values,
    )
    cursor.execute("SET LOCAL ROLE kb_catalog_owner")
    cursor.execute(
        """
        INSERT INTO kb_catalog.import_package (
            space_ref, import_package_ref, manifest_canonical_bytes, manifest_digest,
            producer_identity_source, producer_ref, object_count, total_size_bytes, state, processing_revision,
            terminal_failure_codes, finished_at, terminal_operation_ref
        ) VALUES (
            %(space)s::uuid, %(package)s::uuid, convert_to('{}', 'UTF8'), %(manifest_digest)s,
            'workbench', 'integration-deletion', 1, 1, 'accepted', 1, ARRAY[]::text[], now(), %(operation)s::uuid
        )
        """,
        values,
    )
    cursor.execute(
        """
        INSERT INTO kb_catalog.source (
            space_ref, source_ref, source_label, classification, access_state,
            current_source_version_ref, created_operation_ref, owner_identity_source, owner_ref
        ) VALUES (
            %(space)s::uuid, %(source)s::uuid, 'deletion document', 'internal', 'readable',
            %(version)s::uuid, %(operation)s::uuid, 'workbench', 'integration-deletion'
        )
        """,
        values,
    )
    cursor.execute(
        """
        INSERT INTO kb_catalog.source_version (
            space_ref, source_version_ref, source_ref, import_package_ref, version_label,
            source_lineage_ref, source_version_digest
        ) VALUES (
            %(space)s::uuid, %(version)s::uuid, %(source)s::uuid, %(package)s::uuid,
            'v1', %(lineage)s::uuid, %(manifest_digest)s
        )
        """,
        values,
    )
    cursor.execute(
        """
        INSERT INTO kb_catalog.source_object (
            space_ref, source_object_ref, source_version_ref, relative_path,
            media_type, size_bytes, object_digest, content_object_ref,
            directory_acl_policy_ref, directory_acl_policy_version
        ) VALUES (
            %(space)s::uuid, %(object)s::uuid, %(version)s::uuid, 'document.pdf',
            'application/pdf', 1, %(raw_digest)s, 'sha256:' || encode(%(raw_digest)s, 'hex'), %(policy)s::uuid, 1
        )
        """,
        values,
    )
    cursor.execute(
        """
        INSERT INTO kb_catalog.document_parse_result (
            space_ref, document_parse_result_ref, source_object_ref, parser_identity_digest,
            input_inventory_digest, structure_counts, locator_rebuild_failure_count,
            resource_usage, termination_code, state
        ) VALUES (
            %(space)s::uuid, %(parse)s::uuid, %(object)s::uuid, %(manifest_digest)s,
            %(raw_digest)s, '{}'::jsonb, 0, '{}'::jsonb, 'complete', 'complete'
        )
        """,
        values,
    )
    cursor.execute(
        """
        INSERT INTO kb_catalog.canonical_document (
            space_ref, canonical_document_ref, source_version_ref, document_parse_result_ref,
            content_object_ref, canonical_digest, structural_inventory_digest, size_bytes
        ) VALUES (
            %(space)s::uuid, %(document)s::uuid, %(version)s::uuid, %(parse)s::uuid,
            'sha256:' || encode(%(text_digest)s, 'hex'), %(manifest_digest)s, %(manifest_digest)s, 1
        )
        """,
        values,
    )
    cursor.execute(
        """
        INSERT INTO kb_catalog.malware_scan_result (
            space_ref, malware_scan_result_ref, source_object_ref, scan_stage,
            scanner_identity_digest, input_digest, state
        ) VALUES (
            %(space)s::uuid, %(scan)s::uuid, %(object)s::uuid, 'canonical',
            %(manifest_digest)s, %(text_digest)s, 'clean'
        )
        """,
        values,
    )
    cursor.execute("SET LOCAL ROLE kb_control_owner")
    cursor.execute(
        "INSERT INTO kb_control.cas_object_lifecycle(space_ref,object_digest,size_bytes) VALUES "
        "(%s,%s,1),(%s,%s,1) ON CONFLICT DO NOTHING",
        (space.space_ref, values["raw_digest"], space.space_ref, values["text_digest"]),
    )
    cursor.execute("SET LOCAL ROLE kb_catalog_owner")
    return _uuid7(100), "sha256:" + _digest("canonical-text").hex()


def _delete_deletion_document(pg18: _Pg18Harness, space: _RegisteredSpace, *, expected_rows: int) -> None:
    """按精确空间及对象引用清除本测试已提交的目录行。"""

    with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL DEFERRED")
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        for statement, ref in (
            (
                "DELETE FROM kb_catalog.malware_scan_result WHERE space_ref=%s::uuid "
                "AND malware_scan_result_ref=%s::uuid",
                _uuid7(106),
            ),
            (
                "DELETE FROM kb_catalog.canonical_document WHERE space_ref=%s::uuid "
                "AND canonical_document_ref=%s::uuid",
                _uuid7(105),
            ),
            (
                "DELETE FROM kb_catalog.document_parse_result WHERE space_ref=%s::uuid "
                "AND document_parse_result_ref=%s::uuid",
                _uuid7(104),
            ),
            (
                "DELETE FROM kb_catalog.source_object WHERE space_ref=%s::uuid " "AND source_object_ref=%s::uuid",
                _uuid7(103),
            ),
            (
                "DELETE FROM kb_catalog.source_version WHERE space_ref=%s::uuid " "AND source_version_ref=%s::uuid",
                _uuid7(101),
            ),
            ("DELETE FROM kb_catalog.source WHERE space_ref=%s::uuid " "AND source_ref=%s::uuid", _uuid7(100)),
            (
                "DELETE FROM kb_catalog.import_package WHERE space_ref=%s::uuid " "AND import_package_ref=%s::uuid",
                _uuid7(102),
            ),
        ):
            cursor.execute(statement, (space.space_ref, ref))
            assert cursor.rowcount == expected_rows


def _insert_pending_use_chain(
    cursor: Any,
    space: _RegisteredSpace,
    relations: tuple[str, ...],
) -> tuple[str, ...]:
    """构造未确认的已接受来源链；规范清单保存每个版本的真实关系和对象。"""
    source_ref, _ = _insert_deletion_document(cursor, space)
    versions = (_uuid7(101), *(_uuid7(9200 + index) for index in range(len(relations))))
    lineages: list[dict[str, object]] = []
    objects: list[dict[str, object]] = []
    for index, version_ref in enumerate(versions):
        lineage_ref = _uuid7(107) if index == 0 else _uuid7(9300 + index)
        object_ref = _uuid7(103) if index == 0 else _uuid7(9400 + index)
        lineages.append(
            {
                "space_ref": space.space_ref,
                "source_ref": source_ref,
                "source_lineage_ref": lineage_ref,
                "source_version_ref": version_ref,
                "relation_kind": "initial" if index == 0 else relations[index - 1],
                "previous_source_version_ref": None if index == 0 else versions[index - 1],
                "effective_at": "2020-01-01T00:00:00Z",
            }
        )
        objects.append({"source_object_ref": object_ref, "source_version_ref": version_ref})
        if index == 0:
            continue
        cursor.execute(
            "INSERT INTO kb_catalog.source_version(space_ref,source_version_ref,source_ref,import_package_ref,"
            "version_label,source_lineage_ref,source_version_digest) VALUES(%s,%s,%s,%s,%s,%s,%s)",
            (
                space.space_ref,
                version_ref,
                source_ref,
                _uuid7(102),
                f"v{index + 1}",
                lineage_ref,
                _digest(f"pending-version-{index}"),
            ),
        )
        cursor.execute(
            "INSERT INTO kb_catalog.source_object(space_ref,source_object_ref,source_version_ref,relative_path,"
            "media_type,size_bytes,object_digest,content_object_ref,directory_acl_policy_ref,"
            "directory_acl_policy_version) VALUES(%s,%s,%s,%s,'application/pdf',1,%s,%s,%s,1)",
            (
                space.space_ref,
                object_ref,
                version_ref,
                f"document-{index}.pdf",
                _digest("original-file"),
                "sha256:" + _digest("original-file").hex(),
                _uuid7(108),
            ),
        )
    manifest = {"lineage_declarations": lineages, "objects": objects}
    manifest_digest = hashlib.sha256(canonical_json_bytes_v1(manifest)).digest()
    manifest_bytes = canonical_json_bytes_v1({**manifest, "manifest_digest": "sha256:" + manifest_digest.hex()})
    cursor.execute(
        "UPDATE kb_catalog.import_package SET manifest_canonical_bytes=%s,manifest_digest=%s,"
        "object_count=%s,total_size_bytes=%s WHERE space_ref=%s AND import_package_ref=%s",
        (manifest_bytes, manifest_digest, len(versions), len(versions), space.space_ref, _uuid7(102)),
    )
    cursor.execute(
        "UPDATE kb_catalog.source SET current_source_version_ref=%s WHERE space_ref=%s AND source_ref=%s",
        (versions[-1], space.space_ref, source_ref),
    )
    return versions


def _delete_pending_use_chain(pg18: _Pg18Harness, space: _RegisteredSpace, versions: tuple[str, ...]) -> None:
    """清理本测试附加版本，再释放原资料的对象与解析记录。"""
    with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL DEFERRED")
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        cursor.execute(
            "UPDATE kb_catalog.source SET current_source_version_ref=%s WHERE space_ref=%s AND source_ref=%s",
            (versions[0], space.space_ref, _uuid7(100)),
        )
        cursor.execute(
            "DELETE FROM kb_catalog.source_object WHERE space_ref=%s AND source_version_ref=ANY(%s::uuid[])",
            (space.space_ref, list(versions[1:])),
        )
        cursor.execute(
            "DELETE FROM kb_catalog.source_version WHERE space_ref=%s AND source_version_ref=ANY(%s::uuid[])",
            (space.space_ref, list(versions[1:])),
        )
    _delete_deletion_document(pg18, space, expected_rows=1)
