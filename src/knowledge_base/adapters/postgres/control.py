"""经受控 PostgreSQL 函数实现知识库控制仓储端口。"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime

from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from agent_contracts.runtime.model_configuration import TaskModelBinding
from knowledge_base.adapters.postgres.connection import (
    open_postgres_async_transaction_connection,
    postgres_file_work_notifications_v1,
)
from knowledge_base.adapters.postgres.contract import (
    PostgresCredentialProfileV1,
)
from knowledge_base.adapters.postgres.credentials import PostgresHostControlBindingV1
from knowledge_base.adapters.postgres.errors import postgres_command_errors_v1, postgres_read_errors_v1
from knowledge_base.adapters.postgres.management_catalog import decode_management_page_v1
from knowledge_base.adapters.postgres.protocol import AsyncPostgresTransactionConnectionPort
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.domain.governance.acl import SourceAccessAssignPayloadV1
from knowledge_base.domain.governance.backup_source_inventory import BackupImportManifestsV1, BackupImportManifestV1
from knowledge_base.domain.governance.control import (
    AdministrativeCommandRequestV1,
    AdministrativeCommandTypeV1,
    AdministrativeOperationRecordV1,
    BackupInventoryCaptureV1,
    ControlTransactionIsolationV1,
    MaterialAccessAssignPayloadV1,
    OperationCommandTypeV1,
    OperationFollowUpV1,
    OperationStateV1,
    OperationStatusDetailV1,
    OperationStatusV1,
    VerifiedBackupInventoriesV1,
)
from knowledge_base.domain.governance.management import ManagementQueryV1
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.domain.governance.management_catalog import ManagementCatalogV1
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
from knowledge_base.domain.governance.processing import ImportPreviewProbeV1
from knowledge_base.domain.governance.publication import SpaceRulePublicationV1
from knowledge_base.ports.control import (
    ControlOperationTransactionPort,
)
from knowledge_base.ports.errors import (
    KnowledgeReadError,
    KnowledgeReadFailureV1,
)


class KnowledgeControlAdapterError(RuntimeError):
    """具体控制适配器无法形成冻结结果。"""


@contextmanager
def _control_read_errors() -> Iterator[None]:
    """补充控制目录的缺行和行解码语义，不扩大其他端口的领域异常捕获。

    产出:
        覆盖控制读取及其特有目录结果校验。
    """
    try:
        with postgres_read_errors_v1():
            yield
    except KnowledgeContractError as error:
        raise KnowledgeReadError(KnowledgeReadFailureV1.INTEGRITY_FAILED) from error
    except KnowledgeControlAdapterError as error:
        reason = (
            KnowledgeReadFailureV1.NOT_FOUND
            if str(error) == "operation_not_found"
            else KnowledgeReadFailureV1.INTEGRITY_FAILED
        )
        raise KnowledgeReadError(reason) from error


class PostgresControlOperationRepository:
    """只经受控函数读写 PostgreSQL 管理数据库。"""

    def __init__(self, *, endpoints: KnowledgeServiceEndpointsV1 | None = None,
                 host_control: PostgresHostControlBindingV1 | None = None,
                 build_profile_loader: Callable[[], bytes] | None = None) -> None:
        """绑定容器组合根已经核验的部署端点。

        参数:
            endpoints（KnowledgeServiceEndpointsV1 | None）表示本次 launcher 密封的固定服务端点；直接生产调用可省略。
        """
        self._endpoints = endpoints
        self._host_control = host_control
        self._build_profile_loader = build_profile_loader

    @asynccontextmanager
    async def transaction(
        self,
        isolation: ControlTransactionIsolationV1,
    ) -> AsyncIterator[ControlOperationTransactionPort]:
        """以应用选择的固定隔离级别开启单连接事务。

        参数:
            isolation（ControlTransactionIsolationV1）表示只允许 READ COMMITTED 或 SERIALIZABLE 的隔离合同。

        产出:
            ControlOperationTransactionPort: 仅产生一个绑定当前连接和事务的控制写入端口。
        """

        if not isinstance(isolation, ControlTransactionIsolationV1):
            raise KnowledgeControlAdapterError("control_transaction_isolation_invalid")
        with postgres_command_errors_v1():
            async with (
                open_postgres_async_transaction_connection(
                    PostgresCredentialProfileV1.CONTROL_SERVICE,
                    endpoints=self._endpoints,
                    host_control=self._host_control,
                ) as connection,
                connection.transaction(),
            ):
                async with connection.cursor() as cursor:
                    statement = (
                        "SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"
                        if isolation is ControlTransactionIsolationV1.SERIALIZABLE
                        else "SET TRANSACTION ISOLATION LEVEL READ COMMITTED"
                    )
                    await cursor.execute(statement)
                yield _PostgresControlTransaction(connection, build_profile_loader=self._build_profile_loader)

    async def read_management_page(self, query: ManagementQueryV1) -> ManagementCatalogV1:
        """数据库先限定组织和空间，再读取一页及一个续页标记。"""
        with _control_read_errors():
            async with (
                open_postgres_async_transaction_connection(PostgresCredentialProfileV1.CONTROL_SERVICE,
                                                           endpoints=self._endpoints,
                                                           host_control=self._host_control) as connection,
                connection.transaction(), connection.cursor() as cursor,
            ):
                await cursor.execute("SET TRANSACTION READ ONLY")
                await cursor.execute("SET LOCAL statement_timeout = '5s'")
                await cursor.execute(
                    "SELECT record_ref,record FROM kb_control.read_management_page_v1(%s,%s,%s,%s,%s,%s,%s,%s::jsonb)",
                    (query.view.value,query.organization_context_ref,query.space_ref,query.subject_ref,
                     query.after_ref,query.limit,query.content_digest,_authority_json(query.authority)),
                )
                rows = []
                for _ in range(query.limit + 2):
                    row = await cursor.fetchone()
                    if row is None:
                        break
                    if len(row) != 2:
                        raise KnowledgeControlAdapterError("management_page_row_invalid")
                    rows.append(row)
            if len(rows) > query.limit + 1:
                raise KnowledgeControlAdapterError("management_page_unbounded")
            return decode_management_page_v1(query, [(row[0], row[1]) for row in rows])

    async def read_operation_status(
        self, operation_ref: str, *, authority: ManagementAccessContextV1 | None = None,
    ) -> OperationStatusV1:
        """在独立只读事务重新读取既有操作。

        参数:
            operation_ref（str）表示待读取且由领域层进一步核验的操作 UUIDv7。

        返回:
            OperationStatusV1: 从控制表严格还原的当前权威操作状态。
        """

        with _control_read_errors():
            async with (
                open_postgres_async_transaction_connection(
                    PostgresCredentialProfileV1.CONTROL_SERVICE,
                    endpoints=self._endpoints,
                    host_control=self._host_control,
                ) as connection,
                connection.transaction(),
            ):
                async with connection.cursor() as cursor:
                    await cursor.execute("SET TRANSACTION READ ONLY")
                return await _read_operation_status(connection, operation_ref, authority=authority)

    async def claim_import_preview(self) -> ImportPreviewProbeV1 | None:
        """用数据库心跳避免多实例重复轮询同一资料包。"""
        with postgres_command_errors_v1():
            async with open_postgres_async_transaction_connection(
                PostgresCredentialProfileV1.CONTROL_SERVICE, endpoints=self._endpoints, host_control=self._host_control,
            ) as connection, connection.transaction(), connection.cursor() as cursor:
                await cursor.execute("SELECT * FROM kb_control.claim_import_preview_probe_v1()")
                row = await cursor.fetchone()
                if row is None:
                    return None
                digest = _optional_digest(row[3])
                if digest is None or len(digest) != 32:
                    raise KnowledgeControlAdapterError("import_preview_identity_invalid")
                return ImportPreviewProbeV1(str(row[0]), str(row[1]), str(row[2]), digest)

    async def finish_import_preview(
        self, space_ref: str, package_ref: str, readable: bool | None, viewer: ManagementAccessContextV1 | None = None,
    ) -> str | None:
        """只写观测阶段，操作的导入结果与完成时间保持各自含义。"""
        with postgres_command_errors_v1():
            async with open_postgres_async_transaction_connection(
                PostgresCredentialProfileV1.CONTROL_SERVICE, endpoints=self._endpoints, host_control=self._host_control,
            ) as connection, connection.transaction(), connection.cursor() as cursor:
                await cursor.execute("SELECT kb_control.finish_import_preview_probe_v1(%s,%s,%s,%s::jsonb)",
                                     (space_ref, package_ref, readable, _authority_json(viewer)))
                row = await cursor.fetchone()
                return row[0].isoformat() if row and isinstance(row[0], datetime) else None

    async def file_work_notifications(self) -> AsyncIterator[None]:
        """断线交由订阅者重新连接；无来源、状态或授权信息进入通知。"""
        with _control_read_errors():
            async for _ in postgres_file_work_notifications_v1(
                endpoints=self._endpoints, host_control=self._host_control,
            ):
                yield None

    async def next_workbench_imports(self) -> tuple[str, ...]:
        """在回收过期租约的事务中取得与当前空余名额对应的有序原操作。"""
        with postgres_command_errors_v1():
            async with open_postgres_async_transaction_connection(
                PostgresCredentialProfileV1.CONTROL_SERVICE, endpoints=self._endpoints, host_control=self._host_control,
            ) as connection, connection.transaction(), connection.cursor() as cursor:
                await cursor.execute("SELECT ref::text FROM kb_control.next_workbench_imports_v1() AS ref")
                ready: list[str] = []
                while (row := await cursor.fetchone()) is not None:
                    ready.append(str(row[0]))
                return tuple(ready)

    async def batch_owns_revisions(self, space_ref: str, base: str, current: str, siblings: tuple[str, ...]) -> bool:
        """比较权限变更账本，只对完整覆盖的区间返回成功。"""
        with _control_read_errors():
            async with open_postgres_async_transaction_connection(
                PostgresCredentialProfileV1.CONTROL_SERVICE, endpoints=self._endpoints, host_control=self._host_control,
            ) as connection, connection.transaction(), connection.cursor() as cursor:
                await cursor.execute(
                    "SELECT kb_control.import_batch_owns_revisions_v1(%s,%s,%s,%s::uuid[])",
                    (space_ref, int(base), int(current), list(siblings)),
                )
                row = await cursor.fetchone()
                return row is not None and row[0] is True

    async def read_operation_request_digest(self, operation_ref: str) -> bytes:
        """宿主核对已受理操作的原请求身份；只读一条索引记录，不聚合后台任务明细。"""
        with _control_read_errors():
            async with open_postgres_async_transaction_connection(
                PostgresCredentialProfileV1.CONTROL_SERVICE, endpoints=self._endpoints, host_control=self._host_control,
            ) as connection, connection.transaction(), connection.cursor() as cursor:
                await cursor.execute("SET TRANSACTION READ ONLY")
                await cursor.execute("SET LOCAL statement_timeout='5s'")
                await cursor.execute("SELECT kb_control.read_operation_request_digest_v1(%s)", (operation_ref,))
                row = await cursor.fetchone()
            if row is None or row[0] is None:
                raise KnowledgeControlAdapterError("operation_not_found")
            digest = _optional_digest(row[0])
            if digest is None or len(digest) != 32:
                raise KnowledgeControlAdapterError("operation_request_identity_invalid")
            return digest


    async def read_operation_follow_up(self, operation_ref: str) -> OperationFollowUpV1:
        """一个只读查询复用 outbox 的依赖判断，不聚合操作正文或历史明细。"""
        with _control_read_errors():
            async with open_postgres_async_transaction_connection(
                PostgresCredentialProfileV1.CONTROL_SERVICE, endpoints=self._endpoints, host_control=self._host_control,
            ) as connection, connection.transaction(), connection.cursor() as cursor:
                await cursor.execute("SET TRANSACTION READ ONLY")
                await cursor.execute("SET LOCAL statement_timeout = '3s'")
                await cursor.execute(
                    "SELECT operation_ref,task_types,build_required FROM kb_control.read_operation_followup_v1(%s)",
                    (operation_ref,),
                )
                row = await cursor.fetchone()
            if row is None:
                raise KnowledgeControlAdapterError("operation_not_found")
            if (len(row) != 3 or not isinstance(row[1], list) or type(row[2]) is not bool
                    or any(not isinstance(item, str) for item in row[1])):
                raise KnowledgeControlAdapterError("operation_followup_invalid")
            return OperationFollowUpV1(str(row[0]), tuple(OutboxTaskTypeV1(item) for item in row[1]), row[2])


class _PostgresControlTransaction:
    """绑定到仓储所开启同一连接与同一事务的控制写入对象。"""

    def __init__(self, connection: AsyncPostgresTransactionConnectionPort,
                 *, build_profile_loader: Callable[[], bytes] | None = None) -> None:
        self._connection = connection
        self._build_profile_loader = build_profile_loader

    async def capture_backup_inventory(self, operation_ref: str) -> BackupInventoryCaptureV1:
        """经管理动作闭集捕获清单，并严格还原冻结的五个字段。"""

        async with self._connection.cursor() as cursor:
            await cursor.execute(
                """
                SELECT captured_backup_set_ref, inventory_captured_at,
                       inventory_content_pin_deadline,
                       captured_space_inventory,
                       captured_source_inventory
                  FROM kb_control.apply_administrative_command_v1(
                      'capture_backup_inventory', %s, NULL::uuid, NULL::text,
                      NULL::bytea, NULL::bigint, NULL::bigint, NULL::jsonb,
                      NULL::jsonb, NULL::bytea, NULL::bytea, NULL::bytea
                  )
                """,
                (operation_ref,),
            )
            row = await cursor.fetchone()
        if row is None or len(row) != 5:
            raise KnowledgeControlAdapterError("backup_inventory_capture_missing")
        return BackupInventoryCaptureV1(
            backup_set_ref=str(row[0]),
            captured_at=_require_datetime(row[1]),
            content_pin_deadline=_require_datetime(row[2]),
            space_inventory=_require_mapping(row[3]),
            source_inventory=_require_mapping(row[4]),
        )

    async def read_backup_import_manifests(self, operation_ref: str) -> BackupImportManifestsV1:
        """同连接读取已持久备份限定的原字节；缺少 apply 落库状态必须失败。

        参数:
            operation_ref（str）表示原备份创建操作，仅由 SQL 解析其真实备份关系和包全集。

        返回:
            BackupImportManifestsV1: 原包集合及同一持久来源清单摘要，不提供任意包或文件选择器。
        """
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "SELECT backup_set_ref,source_inventory_digest,import_package_refs,manifest_canonical_bytes "
                "FROM kb_control.read_backup_import_manifests_v1(%s)", (operation_ref,),
            )
            row = await cursor.fetchone()
        if row is None or len(row) != 4 or not isinstance(row[1], bytes):
            raise KnowledgeControlAdapterError("backup_import_manifests_missing")
        refs, payloads = row[2], row[3]
        if not isinstance(refs, list) or not isinstance(payloads, list) or len(refs) != len(payloads):
            raise KnowledgeControlAdapterError("backup_import_manifest_arrays_invalid")
        manifests: list[BackupImportManifestV1] = []
        for ref, payload in zip(refs, payloads, strict=True):
            if not isinstance(payload, bytes):
                raise KnowledgeControlAdapterError("backup_import_manifest_bytes_invalid")
            manifests.append(BackupImportManifestV1(str(ref), payload))
        return BackupImportManifestsV1(str(row[0]), row[1], tuple(manifests))

    async def read_evaluation_model_binding(self, operation_ref: str, request_digest: bytes) -> TaskModelBinding | None:
        """只读取匹配请求摘要的原快照，参数值不从运行中的最新策略补全。"""
        async with self._connection.cursor() as cursor:
            await cursor.execute("SELECT kb_control.read_evaluation_model_binding_v1(%s,%s)",
                                 (operation_ref, request_digest))
            row = await cursor.fetchone()
        return None if row is None or row[0] is None else TaskModelBinding.from_canonical_object(row[0])

    async def apply_administrative_command(
        self,
        request: AdministrativeCommandRequestV1,
        *,
        caller_uid: int,
        verified_backup_inventories: VerifiedBackupInventoriesV1 | None,
        model_binding: TaskModelBinding | None = None,
        authority: ManagementAccessContextV1 | SpaceRulePublicationV1 | None = None,
    ) -> AdministrativeOperationRecordV1:
        """以固定管理动作调用唯一函数，并在同一事务重新读取完整状态逐项核对。"""

        payload_object = request.payload.to_canonical_object()
        if isinstance(request.payload, MaterialAccessAssignPayloadV1):
            # 命令的 uint64 使用十进制字符串；数据库访问变更记录使用数值版本。
            # 只投影 SQL 参数，原请求规范字节和幂等摘要仍由 request 持有。
            payload_object["acl_policy_version"] = request.payload.acl_policy_version
        elif isinstance(request.payload, SourceAccessAssignPayloadV1):
            payload_object = request.payload.database_payload()
        payload_json = canonical_json_bytes_v1(payload_object).decode("utf-8")
        if verified_backup_inventories is None:
            internal_context_json: str | None = None
            space_bytes: bytes | None = None
            source_bytes: bytes | None = None
            artifact_bytes: bytes | None = None
        else:
            internal_context_json = canonical_json_bytes_v1(
                verified_backup_inventories.internal_context_object()
            ).decode("utf-8")
            space_bytes = verified_backup_inventories.space_inventory_canonical_bytes
            source_bytes = verified_backup_inventories.source_inventory_canonical_bytes
            artifact_bytes = verified_backup_inventories.artifact_inventory_canonical_bytes
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                """
                SELECT operation_ref, state, result_digest, failure_code, accepted_at, completed_at
                  FROM kb_control.apply_administrative_command_v1(
                      'apply_command', %s, %s, %s, %s, %s, %s,
                      %s::jsonb, %s::jsonb, %s, %s, %s, %s::bytea, %s::bytea, %s::jsonb, %s::jsonb
                  )
                """,
                (
                    request.operation_ref,
                    request.space_ref,
                    request.command_type.value,
                    request.request_digest,
                    caller_uid,
                    request.expected_access_revision,
                    payload_json,
                    internal_context_json,
                    space_bytes,
                    source_bytes,
                    artifact_bytes,
                    request.canonical_bytes
                    if request.command_type is AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_BUILD
                    else None,
                    self._build_profile_loader()
                    if request.command_type is AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_BUILD
                    and self._build_profile_loader is not None else None,
                    _authority_json(authority),
                    None if model_binding is None else canonical_json_bytes_v1(
                        model_binding.to_canonical_object()).decode("utf-8"),
                ),
            )
            apply_row = await cursor.fetchone()
        if apply_row is None or len(apply_row) != 6 or str(apply_row[0]) != request.operation_ref:
            raise KnowledgeControlAdapterError("administrative_command_result_invalid")
        status = await _read_operation_status(
            self._connection, request.operation_ref,
            authority=authority if isinstance(authority, ManagementAccessContextV1) else None,
        )
        if request.command_type is AdministrativeCommandTypeV1.IMPORT_PACKAGE_ACCEPT:
            requested_manifest_digest = request.payload.to_canonical_object().get("manifest_digest")
            persisted_manifest_digest = status.status_detail.to_json_object().get("import_manifest_digest")
            if not isinstance(requested_manifest_digest, str) or persisted_manifest_digest != requested_manifest_digest:
                raise KnowledgeControlAdapterError("import_manifest_operation_binding_invalid")
        # 数据库函数已经以 operation_ref + request_digest 强制幂等；固定返回合同不回显
        # 数据库已经保存摘要，因此这里不把调用入参伪装成从数据库重新读取的独立结果。
        return AdministrativeOperationRecordV1(status=status)


async def _read_operation_status(
    connection: AsyncPostgresTransactionConnectionPort,
    operation_ref: str,
    *, authority: ManagementAccessContextV1 | None = None,
) -> OperationStatusV1:
    """经冻结只读函数把精确十列转换为领域状态。"""

    async with connection.cursor() as cursor:
        await cursor.execute(
            """
            SELECT operation_ref, space_ref, command_type, state, result_digest,
                   failure_code, accepted_at, completed_at, status_detail, observed_at
              FROM kb_control.read_operation_status_v1(%s,%s::jsonb)
            """,
            (operation_ref,_authority_json(authority)),
        )
        row = await cursor.fetchone()
    if row is None:
        raise KnowledgeControlAdapterError("operation_not_found")
    if len(row) != 10:
        raise KnowledgeControlAdapterError("operation_status_row_invalid")
    try:
        command_type = OperationCommandTypeV1(str(row[2]))
        state = OperationStateV1(str(row[3]))
    except ValueError:
        raise KnowledgeControlAdapterError("operation_status_identity_invalid") from None
    return OperationStatusV1(
        operation_ref=str(row[0]),
        space_ref=None if row[1] is None else str(row[1]),
        command_type=command_type,
        state=state,
        result_digest=_optional_digest(row[4]),
        failure_code=None if row[5] is None else str(row[5]),
        accepted_at=_require_datetime(row[6]),
        completed_at=None if row[7] is None else _require_datetime(row[7]),
        status_detail=OperationStatusDetailV1(_require_mapping(row[8])),
        observed_at=_require_datetime(row[9]),
    )


def _authority_json(authority: ManagementAccessContextV1 | SpaceRulePublicationV1 | None) -> str | None:
    """系统宿主调用与有主体的请求明确区分；数据库参数不能由 HTTP 载荷补写。"""
    return None if authority is None else canonical_json_bytes_v1(authority.to_json_object()).decode("utf-8")


def _require_datetime(value: object) -> datetime:
    """拒绝 psycopg 返回字段的类型与登记合同不一致。"""

    if not isinstance(value, datetime):
        raise KnowledgeControlAdapterError("postgres_datetime_value_invalid")
    return value


def _require_mapping(value: object) -> Mapping[str, object]:
    """拒绝 JSONB 固定字段集不是对象或键不是文本。"""

    if not isinstance(value, Mapping):
        raise KnowledgeControlAdapterError("postgres_json_value_invalid")
    result: dict[str, object] = {}
    for key, nested in value.items():
        if not isinstance(key, str):
            raise KnowledgeControlAdapterError("postgres_json_value_invalid")
        result[key] = nested
    return result


def _optional_digest(value: object) -> bytes | None:
    """把 psycopg 的 bytea 结果规范化为不可变 bytes。"""

    if value is None:
        return None
    if isinstance(value, bytes | bytearray | memoryview):
        return bytes(value)
    raise KnowledgeControlAdapterError("postgres_digest_value_invalid")
