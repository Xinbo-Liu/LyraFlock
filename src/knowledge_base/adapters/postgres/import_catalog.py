"""只经资料导入受控函数推进 PostgreSQL 目录状态。"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1, require_uuidv7_v1
from knowledge_base.adapters.postgres.cas_publication import register_cas_publication_v1
from knowledge_base.adapters.postgres.connection import (
    open_postgres_async_transaction_connection,
)
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.domain.build.cas_publication import CasPublicationObjectV1
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.domain.import_processing.diagnostics import ImportDiagnosticV1, import_diagnostics_v1
from knowledge_base.domain.import_processing.imports import ImmutableImportPackageV1
from knowledge_base.ports.imports import (
    ImportCatalogRejected,
    ImportProcessingClaimLostError,
    ImportProcessingClaimV1,
    ImportProcessingStageV1,
    ImportPublicationWait,
    ImportTerminalStateV1,
)

__all__ = ["PostgresImportCatalog", "PostgresImportCatalogError"]

_FAILURE_CODE = re.compile(r"[a-z][a-z0-9_]{0,127}")
_SHA256_DIGEST = re.compile(r"sha256:([0-9a-f]{64})")
_CLAIM_LOST_DATABASE_MESSAGES = frozenset(
    {
        "import_advance_operation_state_conflict",
        "import_heartbeat_operation_state_conflict",
        "import_package_commit_revision_or_claim_conflict",
        "import_processing_claim_expired",
        "import_processing_revision_or_claim_conflict",
        "import_terminal_operation_state_conflict",
    }
)
_COMMIT_RESULT_FIELDS = frozenset(
    {
        "commit_kind",
        "space_ref",
        "import_package_ref",
        "state",
        "catalog_graph_digest",
        "source_refs",
        "source_version_refs",
    }
)


class PostgresImportCatalogError(RuntimeError):
    """受控函数的输入或返回值不符合资料导入合同。"""


class PostgresImportCatalog:
    """用固定资料处理角色执行领取、续期、推进、失败和最终提交。"""

    def __init__(self, *, endpoints: KnowledgeServiceEndpointsV1) -> None:
        """绑定资料导入角色使用的已核验 PostgreSQL 服务端点。

        参数:
            endpoints（KnowledgeServiceEndpointsV1）表示已通过封闭配置核验的服务端点集合。
        """

        if not isinstance(endpoints, KnowledgeServiceEndpointsV1):
            raise TypeError("import_catalog_service_endpoints_invalid")
        self._endpoints = endpoints

    async def claim(
        self,
        *,
        package: ImmutableImportPackageV1,
        operation_ref: str,
        claim_ref: str,
        claim_expires_at: datetime,
    ) -> ImportProcessingClaimV1 | None:
        """在一个事务内绑定规范清单与首个有截止时间的独占处理记录。

        参数:
            package（ImmutableImportPackageV1）表示已核验且内容不可变的资料包清单。
            operation_ref（str）表示关联本次导入操作的规范 UUIDv7。
            claim_ref（str）表示本次独占处理记录的规范 UUIDv7。
            claim_expires_at（datetime）表示数据库时钟域内的 UTC 失效时刻。

        返回:
            ImportProcessingClaimV1 | None: 新领取的处理记录；已有有效领取时返回 ``None``。
        """

        if not isinstance(package, ImmutableImportPackageV1):
            raise PostgresImportCatalogError("import_package_contract_invalid")
        _require_uuidv7(operation_ref, field_name="operation_ref")
        _require_uuidv7(claim_ref, field_name="claim_ref")
        _require_utc_datetime(claim_expires_at, field_name="claim_expires_at")
        manifest_digest = _decode_sha256(package.manifest_digest, field_name="manifest_digest")
        async with (
            open_postgres_async_transaction_connection(
                PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE,
                endpoints=self._endpoints,
            ) as connection,
            connection.transaction(),
            connection.cursor() as cursor,
        ):
            await cursor.execute(
                """
                SELECT space_ref, import_package_ref, state, processing_stage,
                       processing_revision, processing_claim_ref,
                       processing_claim_expires_at, processing_operation_ref
                  FROM kb_control.claim_import_package(
                      %s::uuid, %s::uuid, %s::bytea, %s::bytea, %s::bytea,
                      %s::uuid, %s::timestamptz, %s::uuid
                  )
                """,
                (
                    package.space_ref,
                    package.package_ref,
                    package.manifest_canonical_bytes,
                    package.manifest_digest_input_canonical_bytes,
                    manifest_digest,
                    claim_ref,
                    claim_expires_at,
                    operation_ref,
                ),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        return _claim_from_processing_row(
            row,
            expected_space_ref=package.space_ref,
            expected_package_ref=package.package_ref,
            expected_claim_ref=claim_ref,
            expected_operation_ref=operation_ref,
        )

    async def heartbeat(
        self,
        *,
        claim: ImportProcessingClaimV1,
        claim_expires_at: datetime,
    ) -> ImportProcessingClaimV1:
        """按当前修订延长同一独占处理记录，并核对数据库返回的唯一身份。

        参数:
            claim（ImportProcessingClaimV1）表示数据库先前签发且尚未失效的处理记录。
            claim_expires_at（datetime）表示续期后的 UTC 失效时刻。

        返回:
            ImportProcessingClaimV1: 修订号递增一且阶段不变的续期处理记录。
        """

        _require_claim(claim)
        _require_utc_datetime(claim_expires_at, field_name="claim_expires_at")
        row = await _execute_processing_transition(
            """
            SELECT space_ref, import_package_ref, state, processing_stage,
                   processing_revision, processing_claim_ref,
                   processing_claim_expires_at, processing_operation_ref
              FROM kb_control.heartbeat_import_package(
                  %s::uuid, %s::uuid, %s::bigint, %s::uuid, %s::timestamptz
              )
            """,
            (
                claim.space_ref,
                claim.import_package_ref,
                claim.processing_revision,
                claim.processing_claim_ref,
                claim_expires_at,
            ),
            endpoints=self._endpoints,
        )
        renewed = _claim_from_processing_row(
            row,
            expected_space_ref=claim.space_ref,
            expected_package_ref=claim.import_package_ref,
            expected_claim_ref=claim.processing_claim_ref,
            expected_operation_ref=claim.processing_operation_ref,
        )
        if (
            renewed.processing_revision != claim.processing_revision + 1
            or renewed.processing_stage != claim.processing_stage
            or renewed.processing_claim_expires_at != claim_expires_at
        ):
            raise PostgresImportCatalogError("import_heartbeat_database_row_mismatch")
        return renewed

    async def advance(
        self,
        *,
        claim: ImportProcessingClaimV1,
        next_stage: ImportProcessingStageV1,
        claim_expires_at: datetime,
    ) -> ImportProcessingClaimV1:
        """经受控函数按数据库状态机推进一个资料处理阶段。

        参数:
            claim（ImportProcessingClaimV1）表示当前阶段对应的数据库处理记录。
            next_stage（ImportProcessingStageV1）表示状态机允许进入的下一处理阶段。
            claim_expires_at（datetime）表示新阶段独占处理记录的 UTC 失效时刻。

        返回:
            ImportProcessingClaimV1: 修订号递增一并进入目标阶段的处理记录。
        """

        _require_claim(claim)
        if not isinstance(next_stage, ImportProcessingStageV1):
            raise PostgresImportCatalogError("import_next_stage_invalid")
        _require_utc_datetime(claim_expires_at, field_name="claim_expires_at")
        row = await _execute_processing_transition(
            """
            SELECT space_ref, import_package_ref, state, processing_stage,
                   processing_revision, processing_claim_ref,
                   processing_claim_expires_at, processing_operation_ref
              FROM kb_control.advance_import_package(
                  %s::uuid, %s::uuid, %s::bigint, %s::uuid, %s::text,
                  %s::timestamptz, NULL::text, NULL::text[]
              )
            """,
            (
                claim.space_ref,
                claim.import_package_ref,
                claim.processing_revision,
                claim.processing_claim_ref,
                next_stage.value,
                claim_expires_at,
            ),
            endpoints=self._endpoints,
        )
        advanced = _claim_from_processing_row(
            row,
            expected_space_ref=claim.space_ref,
            expected_package_ref=claim.import_package_ref,
            expected_claim_ref=claim.processing_claim_ref,
            expected_operation_ref=claim.processing_operation_ref,
        )
        if (
            advanced.processing_revision != claim.processing_revision + 1
            or advanced.processing_stage != next_stage.value
            or advanced.processing_claim_expires_at != claim_expires_at
        ):
            raise PostgresImportCatalogError("import_advance_database_row_mismatch")
        return advanced

    async def fail(
        self,
        *,
        claim: ImportProcessingClaimV1,
        terminal_state: ImportTerminalStateV1,
        failure_codes: Sequence[str],
        diagnostics: Sequence[ImportDiagnosticV1] = (),
    ) -> None:
        """通过受控函数写入失败结束状态，不直接修改资料包或操作记录。

        参数:
            claim（ImportProcessingClaimV1）表示当前仍由调用方持有的数据库处理记录。
            terminal_state（ImportTerminalStateV1）表示状态机允许的失败结束状态。
            failure_codes（Sequence[str]）表示去重排序后写入目录的稳定失败代码。
            diagnostics（Sequence[ImportDiagnosticV1]）表示与失败状态在同一事务保存的有界文件及部件诊断。

        副作用:
            在一个 PostgreSQL 事务内结束资料处理并释放独占记录。
        """

        _require_claim(claim)
        if not isinstance(terminal_state, ImportTerminalStateV1):
            raise PostgresImportCatalogError("import_terminal_state_invalid")
        codes = _require_failure_codes(failure_codes)
        details = [detail.to_object() for detail in diagnostics]
        import_diagnostics_v1(details)
        try:
            async with (
                open_postgres_async_transaction_connection(
                    PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE,
                    endpoints=self._endpoints,
                ) as connection,
                connection.transaction(),
                connection.cursor() as cursor,
            ):
                await cursor.execute(
                    """
                    SELECT space_ref, import_package_ref, state, processing_revision,
                           terminal_failure_codes, terminal_operation_ref
                      FROM kb_control.advance_import_package(
                          %s::uuid, %s::uuid, %s::bigint, %s::uuid, NULL::text,
                          NULL::timestamptz, %s::text, %s::text[], %s::jsonb
                      )
                    """,
                    (
                        claim.space_ref,
                        claim.import_package_ref,
                        claim.processing_revision,
                        claim.processing_claim_ref,
                        terminal_state.value,
                        list(codes),
                        json.dumps(details, ensure_ascii=False),
                    ),
                )
                row = await cursor.fetchone()
        except Exception as error:
            _raise_claim_lost_if_reported(error)
            raise
        if row is None or len(row) != 6:
            raise PostgresImportCatalogError("import_terminal_database_row_missing")
        returned_codes = _require_text_sequence(row[4], field_name="terminal_failure_codes")
        if (
            str(row[0]) != claim.space_ref
            or str(row[1]) != claim.import_package_ref
            or str(row[2]) != terminal_state.value
            or _require_int(row[3], field_name="processing_revision") != claim.processing_revision + 1
            or returned_codes != codes
            or str(row[5]) != claim.processing_operation_ref
        ):
            raise PostgresImportCatalogError("import_terminal_database_row_mismatch")

    async def register_publication(
        self,
        *,
        claim: ImportProcessingClaimV1,
        objects: Sequence[CasPublicationObjectV1],
    ) -> ImportPublicationWait | None:
        """独立提交以原 claim 为发布组的整包集合，核对原操作和包归属。"""
        _require_claim(claim)
        return await register_cas_publication_v1(
            publication_ref=claim.processing_claim_ref,
            producer={
                "space_ref": claim.space_ref,
                "operation_ref": claim.processing_operation_ref,
                "producer_kind": "import",
                "producer_ref": claim.import_package_ref,
                "producer_claim_ref": claim.processing_claim_ref,
            },
            objects=objects,
            endpoints=self._endpoints,
        )

    async def commit(
        self,
        *,
        claim: ImportProcessingClaimV1,
        manifest_digest_input_canonical_bytes: bytes,
        acl_policy_validation_bytes: Sequence[Mapping[str, object]],
        object_results: Sequence[Mapping[str, object]],
    ) -> Mapping[str, object]:
        """把完整核验树编码为规范 JSON，并在单个受控事务中提交。

        参数:
            claim（ImportProcessingClaimV1）表示已进入目录提交阶段的数据库处理记录。
            manifest_digest_input_canonical_bytes（bytes）表示生成清单摘要时使用的规范字节。
            acl_policy_validation_bytes（Sequence[Mapping[str, object]]）表示已核验的访问策略证据集合。
            object_results（Sequence[Mapping[str, object]]）表示各资料对象的确定性处理结果集合。

        返回:
            Mapping[str, object]: 经字段、身份和摘要检查后的固定提交回执。
        """

        _require_claim(claim)
        if claim.processing_stage != ImportProcessingStageV1.CATALOG_COMMIT.value:
            raise PostgresImportCatalogError("import_commit_stage_invalid")
        if not isinstance(manifest_digest_input_canonical_bytes, bytes):
            raise PostgresImportCatalogError("manifest_digest_input_bytes_invalid")
        acl_rows = _require_mapping_sequence(
            acl_policy_validation_bytes,
            field_name="acl_policy_validation_bytes",
            allow_empty=False,
        )
        result_rows = _require_mapping_sequence(
            object_results,
            field_name="object_results",
            allow_empty=False,
        )
        commit_document: dict[str, object] = {
            "acl_policy_validation_bytes": list(acl_rows),
            "commit_kind": "import_package",
            "cas_publication_ref": claim.processing_claim_ref,
            "expected_revision": claim.processing_revision,
            "import_package_ref": claim.import_package_ref,
            "processing_claim_ref": claim.processing_claim_ref,
            "manifest_digest_input_canonical_bytes_hex": (manifest_digest_input_canonical_bytes.hex()),
            "object_results": list(result_rows),
            "operation_ref": claim.processing_operation_ref,
            "space_ref": claim.space_ref,
        }
        try:
            commit_json = canonical_json_bytes_v1(commit_document).decode("utf-8")
        except (KnowledgeContractError, UnicodeError):
            raise PostgresImportCatalogError("import_commit_document_invalid") from None
        try:
            async with (
                open_postgres_async_transaction_connection(
                    PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE,
                    endpoints=self._endpoints,
                ) as connection,
                connection.transaction(),
                connection.cursor() as cursor,
            ):
                await cursor.execute(
                    "SELECT kb_control.commit_import_package(%s::jsonb)",
                    (commit_json,),
                )
                row = await cursor.fetchone()
        except Exception as error:
            _raise_claim_lost_if_reported(error)
            reason = getattr(getattr(error, "diag", None), "message_primary", None)
            if reason in (
                "import_content_already_exists",
                "visual_backfill_source_changed",
                "visual_backfill_coverage_incomplete",
            ):
                raise ImportCatalogRejected(reason) from error
            raise
        if row is None or len(row) != 1:
            raise PostgresImportCatalogError("import_commit_result_missing")
        return _validate_commit_result(
            row[0],
            expected_space_ref=claim.space_ref,
            expected_package_ref=claim.import_package_ref,
        )


async def _execute_processing_transition(
    statement: str,
    parameters: Sequence[object],
    *,
    endpoints: KnowledgeServiceEndpointsV1,
) -> Sequence[object]:
    """在独立事务内执行一个返回唯一 processing 数据库行的受控函数。"""

    try:
        async with (
            open_postgres_async_transaction_connection(
                PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE,
                endpoints=endpoints,
            ) as connection,
            connection.transaction(),
            connection.cursor() as cursor,
        ):
            await cursor.execute(statement, parameters)
            row = await cursor.fetchone()
    except Exception as error:
        _raise_claim_lost_if_reported(error)
        raise
    if row is None:
        raise PostgresImportCatalogError("import_processing_database_row_missing")
    return row


def _raise_claim_lost_if_reported(error: Exception) -> None:
    """只把数据库明确报告的修订号或占用冲突转换为固定异常。"""

    diagnostic = getattr(error, "diag", None)
    message = getattr(diagnostic, "message_primary", None)
    if not isinstance(message, str):
        message = str(error).splitlines()[0].strip()
    if message in _CLAIM_LOST_DATABASE_MESSAGES:
        raise ImportProcessingClaimLostError(message) from error


def _claim_from_processing_row(
    row: Sequence[object],
    *,
    expected_space_ref: str,
    expected_package_ref: str,
    expected_claim_ref: str,
    expected_operation_ref: str,
) -> ImportProcessingClaimV1:
    """严格转换受控函数返回的八列 processing 记录。"""

    if len(row) != 8:
        raise PostgresImportCatalogError("import_processing_database_column_count_invalid")
    stage = str(row[3])
    try:
        ImportProcessingStageV1(stage)
    except ValueError:
        raise PostgresImportCatalogError("import_processing_stage_database_value_invalid") from None
    result = ImportProcessingClaimV1(
        space_ref=str(row[0]),
        import_package_ref=str(row[1]),
        processing_stage=stage,
        processing_revision=_require_int(row[4], field_name="processing_revision"),
        processing_claim_ref=str(row[5]),
        processing_claim_expires_at=_require_utc_datetime(row[6], field_name="processing_claim_expires_at"),
        processing_operation_ref=str(row[7]),
    )
    if (
        str(row[2]) != "processing"
        or result.space_ref != expected_space_ref
        or result.import_package_ref != expected_package_ref
        or result.processing_claim_ref != expected_claim_ref
        or result.processing_operation_ref != expected_operation_ref
    ):
        raise PostgresImportCatalogError("import_processing_database_identity_mismatch")
    _require_claim(result)
    return result


def _validate_commit_result(
    value: object,
    *,
    expected_space_ref: str,
    expected_package_ref: str,
) -> Mapping[str, object]:
    """核对 commit_import_package 的固定七字段 JSONB 结果。"""

    if not isinstance(value, Mapping):
        raise PostgresImportCatalogError("import_commit_result_invalid")
    result: dict[str, object] = {}
    for key, nested in value.items():
        if not isinstance(key, str):
            raise PostgresImportCatalogError("import_commit_result_invalid")
        result[key] = nested
    if set(result) != _COMMIT_RESULT_FIELDS:
        raise PostgresImportCatalogError("import_commit_result_fields_invalid")
    if (
        result.get("commit_kind") != "import_package"
        or result.get("state") != "accepted"
        or result.get("space_ref") != expected_space_ref
        or result.get("import_package_ref") != expected_package_ref
    ):
        raise PostgresImportCatalogError("import_commit_result_identity_mismatch")
    _decode_sha256(result.get("catalog_graph_digest"), field_name="catalog_graph_digest")
    _require_sorted_uuidv7_sequence(result.get("source_refs"), field_name="source_refs")
    _require_sorted_uuidv7_sequence(result.get("source_version_refs"), field_name="source_version_refs")
    return dict(result)


def _require_claim(value: object) -> ImportProcessingClaimV1:
    """验证调用方没有伪造数据库返回的操作、空间、清单、独占记录或修订身份。"""

    if not isinstance(value, ImportProcessingClaimV1):
        raise PostgresImportCatalogError("import_processing_claim_invalid")
    _require_uuidv7(value.space_ref, field_name="space_ref")
    _require_uuidv7(value.import_package_ref, field_name="import_package_ref")
    _require_uuidv7(value.processing_claim_ref, field_name="processing_claim_ref")
    _require_uuidv7(value.processing_operation_ref, field_name="processing_operation_ref")
    if type(value.processing_revision) is not int or value.processing_revision < 1:
        raise PostgresImportCatalogError("processing_revision_invalid")
    try:
        ImportProcessingStageV1(value.processing_stage)
    except ValueError:
        raise PostgresImportCatalogError("processing_stage_invalid") from None
    _require_utc_datetime(
        value.processing_claim_expires_at,
        field_name="processing_claim_expires_at",
    )
    return value


def _require_uuidv7(value: object, *, field_name: str) -> str:
    """要求规范小写 RFC 9562 UUIDv7。"""

    try:
        return require_uuidv7_v1(value, field_name=field_name)
    except KnowledgeContractError:
        raise PostgresImportCatalogError(f"{field_name}_invalid") from None


def _require_utc_datetime(value: object, *, field_name: str) -> datetime:
    """要求有限、带时区且偏移为零的 PostgreSQL 时间。"""

    if not isinstance(value, datetime) or value.tzinfo is None:
        raise PostgresImportCatalogError(f"{field_name}_invalid")
    offset = value.utcoffset()
    if offset != UTC.utcoffset(value):
        raise PostgresImportCatalogError(f"{field_name}_invalid")
    return value


def _decode_sha256(value: object, *, field_name: str) -> bytes:
    """把带算法前缀摘要转换为精确 32 字节 bytea。"""

    if not isinstance(value, str):
        raise PostgresImportCatalogError(f"{field_name}_invalid")
    match = _SHA256_DIGEST.fullmatch(value)
    if match is None:
        raise PostgresImportCatalogError(f"{field_name}_invalid")
    return bytes.fromhex(match.group(1))


def _require_int(value: object, *, field_name: str) -> int:
    """拒绝 bool 与非整数数据库字段。"""

    if type(value) is not int or value < 1:
        raise PostgresImportCatalogError(f"{field_name}_database_value_invalid")
    return value


def _require_failure_codes(value: Sequence[str]) -> tuple[str, ...]:
    """要求非空、UTF-8 字节递增、去重的固定形状失败代码。"""

    if isinstance(value, str | bytes | bytearray) or not value:
        raise PostgresImportCatalogError("import_failure_codes_invalid")
    codes = tuple(value)
    if not all(isinstance(code, str) and _FAILURE_CODE.fullmatch(code) for code in codes) or list(codes) != sorted(
        set(codes), key=lambda code: code.encode("utf-8")
    ):
        raise PostgresImportCatalogError("import_failure_codes_invalid")
    return codes


def _require_text_sequence(value: object, *, field_name: str) -> tuple[str, ...]:
    """严格恢复 PostgreSQL text[]。"""

    if not isinstance(value, Sequence) or isinstance(value, str | bytes | bytearray):
        raise PostgresImportCatalogError(f"{field_name}_database_value_invalid")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise PostgresImportCatalogError(f"{field_name}_database_value_invalid")
        result.append(item)
    return tuple(result)


def _require_mapping_sequence(
    value: object,
    *,
    field_name: str,
    allow_empty: bool,
) -> tuple[Mapping[str, object], ...]:
    """要求 JSON 数组的每一项都是文本键对象。"""

    if not isinstance(value, Sequence) or isinstance(value, str | bytes | bytearray) or (not allow_empty and not value):
        raise PostgresImportCatalogError(f"{field_name}_invalid")
    result: list[Mapping[str, object]] = []
    for item in value:
        if not isinstance(item, Mapping):
            raise PostgresImportCatalogError(f"{field_name}_invalid")
        copied: dict[str, object] = {}
        for key, nested in item.items():
            if not isinstance(key, str):
                raise PostgresImportCatalogError(f"{field_name}_invalid")
            copied[key] = nested
        result.append(copied)
    return tuple(result)


def _require_sorted_uuidv7_sequence(value: object, *, field_name: str) -> tuple[str, ...]:
    """验证 JSONB 返回的非空 UUIDv7 数组按 UUID 字节递增。"""

    if not isinstance(value, Sequence) or isinstance(value, str | bytes | bytearray) or not value:
        raise PostgresImportCatalogError(f"{field_name}_result_value_invalid")
    items = tuple(_require_uuidv7(item, field_name=field_name) for item in value)
    if list(items) != sorted(set(items), key=lambda item: uuid.UUID(item).bytes):
        raise PostgresImportCatalogError(f"{field_name}_result_order_invalid")
    return items
