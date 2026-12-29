"""验证控制应用服务的事务、身份、迁移和固定内部编排。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import cast
from unittest.mock import AsyncMock

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from agent_contracts.runtime.model_configuration import TaskModelBinding, initial_model_generations
from knowledge_base.adapters.postgres.control import (
    KnowledgeControlAdapterError,
    PostgresControlOperationRepository,
    _PostgresControlTransaction,
)
from knowledge_base.adapters.postgres.protocol import AsyncPostgresTransactionConnectionPort
from knowledge_base.application.control.database_migration import (
    KnowledgeDatabaseMigrationService,
)
from knowledge_base.application.control.internal_tasks import (
    KnowledgeInternalControlService,
)
from knowledge_base.application.control.operations import (
    ControlRepositoryIntegrityError,
    KnowledgeControlService,
)
from knowledge_base.domain.governance.backup_source_inventory import BackupImportManifestsV1
from knowledge_base.domain.governance.control import (
    AdministrativeCommandRequestV1,
    AdministrativeCommandTypeV1,
    AdministrativeOperationRecordV1,
    BackupCreatePayloadV1,
    BackupInventoryCaptureV1,
    ControlTransactionIsolationV1,
    DatabaseMigrationBindingV1,
    DatabaseMigrationResultV1,
    ImportPackageAcceptPayloadV1,
    InternalControlCommandV1,
    InternalControlTaskResultV1,
    InternalDueTaskSetV1,
    InternalScheduledInvocationV1,
    KnowledgeAudienceKindV1,
    KnowledgeVersionEvaluatePayloadV1,
    MaterialAccessAssignPayloadV1,
    OperationCommandTypeV1,
    OperationFollowUpV1,
    OperationStateV1,
    OperationStatusDetailV1,
    OperationStatusV1,
    SpaceClosePayloadV1,
    SpaceRegisterPayloadV1,
    VerifiedBackupInventoriesV1,
    parse_canonical_administrative_request_v1,
)
from knowledge_base.domain.governance.management import ManagementQueryV1
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.domain.governance.management_catalog import ManagementCatalogV1
from tests.unit.knowledge_base._version_test_support import make_knowledge_contract_baseline

_OPERATION_REF = "018f0a12-3456-7abc-8123-456789abcdef"
_OTHER_OPERATION_REF = "018f0a12-3457-7abc-8123-456789abcdef"
_SPACE_REF = "018f0a12-3458-7abc-8123-456789abcdef"
_OTHER_SPACE_REF = "018f0a12-3459-7abc-8123-456789abcdef"
_BACKUP_REF = "018f0a12-345a-7abc-8123-456789abcdef"
_ACCEPTED_AT = datetime(2026, 8, 29, 8, 0, tzinfo=UTC)
_COMPLETED_AT = datetime(2026, 8, 29, 8, 1, tzinfo=UTC)
_DIGEST = b"d" * 32
_SHA256 = "sha256:" + "ab" * 32
_MIGRATION_BASELINE = make_knowledge_contract_baseline(_SHA256, "sha256:" + "cd" * 32)
_MIGRATION_DDL_SHA256 = "sha256:" + "ef" * 32
_LAUNCHER_BINDING_RECORD = "sha256:" + "22" * 32
_PROJECT_IMAGE_VERIFICATION_RECORD = "sha256:" + "33" * 32
_PROJECT_IMAGE_MANIFEST = "sha256:" + "44" * 32
_MIGRATION_BINDING = DatabaseMigrationBindingV1(
    version_baseline=_MIGRATION_BASELINE,
    migration_artifact_version="v0.0.3",
    migration_filename="baseline.sql",
    ddl_sha256=_MIGRATION_DDL_SHA256,
    locked_catalog_identity_digest=_DIGEST,
    launcher_binding_record_digest=_LAUNCHER_BINDING_RECORD,
    project_image_verification_record_digest=_PROJECT_IMAGE_VERIFICATION_RECORD,
    project_image_manifest_digest=_PROJECT_IMAGE_MANIFEST,
)


def _request() -> AdministrativeCommandRequestV1:
    """返回一条带空间、适合身份负向变异的合法命令。"""

    return AdministrativeCommandRequestV1(
        operation_ref=_OPERATION_REF,
        command_type=AdministrativeCommandTypeV1.SPACE_CLOSE,
        space_ref=_SPACE_REF,
        expected_access_revision=7,
        payload=SpaceClosePayloadV1(),
    )


def _backup_request() -> AdministrativeCommandRequestV1:
    """返回无公开 payload 的全局备份命令。"""

    return AdministrativeCommandRequestV1(
        operation_ref=_OPERATION_REF,
        command_type=AdministrativeCommandTypeV1.BACKUP_CREATE,
        space_ref=None,
        expected_access_revision=None,
        payload=BackupCreatePayloadV1(),
    )


def _import_request() -> AdministrativeCommandRequestV1:
    """返回摘要与操作必须由数据库逐字绑定的资料导入请求。"""

    return AdministrativeCommandRequestV1(
        operation_ref=_OPERATION_REF,
        command_type=AdministrativeCommandTypeV1.IMPORT_PACKAGE_ACCEPT,
        space_ref=_SPACE_REF,
        expected_access_revision=7,
        payload=ImportPackageAcceptPayloadV1(manifest_digest=_SHA256),
    )


def _status(
    *,
    state: OperationStateV1 = OperationStateV1.ACCEPTED,
    operation_ref: str = _OPERATION_REF,
    command_type: OperationCommandTypeV1 = OperationCommandTypeV1.SPACE_CLOSE,
    space_ref: str | None = _SPACE_REF,
    failure_code: str = "synthetic_failure",
) -> OperationStatusV1:
    """按允许状态集合构造仅含合法固定字段的仓储记录。"""

    terminal = state in {
        OperationStateV1.SUCCEEDED,
        OperationStateV1.FAILED_RETRYABLE,
        OperationStateV1.FAILED_TERMINAL,
    }
    failed = state in {OperationStateV1.FAILED_RETRYABLE, OperationStateV1.FAILED_TERMINAL}
    return OperationStatusV1(
        operation_ref=operation_ref,
        space_ref=space_ref,
        command_type=command_type,
        state=state,
        result_digest=_DIGEST if terminal else None,
        failure_code=failure_code if failed else None,
        accepted_at=_ACCEPTED_AT,
        completed_at=_COMPLETED_AT if terminal else None,
        status_detail=OperationStatusDetailV1({}),
        observed_at=_COMPLETED_AT,
    )


def _backup_status() -> OperationStatusV1:
    """返回全局备份操作的合法受理状态。"""

    return _status(command_type=OperationCommandTypeV1.BACKUP_CREATE, space_ref=None)


def _capture() -> BackupInventoryCaptureV1:
    """返回空实例备份的同快照两份结构化清单。"""

    captured_at = datetime(2026, 8, 29, 8, 0, 0, tzinfo=UTC)
    captured_text = "2026-08-29T08:00:00.000000Z"
    common: dict[str, object] = {
        "schema_version": 1,
        "backup_set_ref": _BACKUP_REF,
        "captured_at": captured_text,
        "members": [],
    }
    return BackupInventoryCaptureV1(
        backup_set_ref=_BACKUP_REF,
        captured_at=captured_at,
        content_pin_deadline=captured_at + timedelta(hours=2),
        space_inventory=common,
        source_inventory=dict(common),
    )


def _artifact_inventory(capture: BackupInventoryCaptureV1) -> Mapping[str, object]:
    """构造一项本机制品清单，固定冻结字段与排序。"""

    return {
        "schema_version": 1,
        "backup_set_ref": capture.backup_set_ref,
        "captured_at": "2026-08-29T08:00:00.000000Z",
        "members": [
            {
                "artifact_kind": "candidate_lock",
                "artifact_id": _MIGRATION_BASELINE.document_version,
                "location_kind": "local_file",
                "relative_path": "docs/knowledge_base/contract/candidate-lock.json",
                "durable_ref": None,
                "sha256": _SHA256,
                "size_bytes": 7,
            }
        ],
        "recovery_key_refs": ["recovery-key-v1"],
    }


def test_backup_capture_normalizes_postgres_timestamp_and_uint64_machine_encoding() -> None:
    """PostgreSQL JSONB 的时区文本与 bigint 必须形成唯一 RFC 8785 机器编码。"""

    captured_at = datetime(2026, 8, 29, 8, 0, tzinfo=UTC)
    capture = BackupInventoryCaptureV1(
        backup_set_ref=_BACKUP_REF,
        captured_at=captured_at,
        content_pin_deadline=captured_at + timedelta(hours=1),
        space_inventory={
            "schema_version": 1,
            "backup_set_ref": _BACKUP_REF,
            "captured_at": "2026-08-29T08:00:00+00:00",
            "members": [
                {
                    "space_ref": _SPACE_REF,
                    "access_revision": 7,
                    "active_knowledge_version_ref": None,
                    "qdrant_snapshot_ref": None,
                }
            ],
        },
        source_inventory={
            "schema_version": 1,
            "backup_set_ref": _BACKUP_REF,
            "captured_at": "2026-08-29T08:00:00+00:00",
            "members": [],
        },
    )

    assert b'"access_revision":"7"' in capture.space_inventory_canonical_bytes
    assert b'"captured_at":"2026-08-29T08:00:00.000000Z"' in (capture.space_inventory_canonical_bytes)
    with pytest.raises(KnowledgeContractError, match="schema_version 必须为 1"):
        replace(capture, space_inventory={**capture.space_inventory, "schema_version": True})
    with pytest.raises(KnowledgeContractError, match="schema_version 必须为 1"):
        replace(capture, source_inventory={**capture.source_inventory, "schema_version": True})


@pytest.mark.parametrize(
    "failure_code",
    ("password=secret", "UPPERCASE", "vendor.failure", "x" * 129, "bidi\u202esecret"),
)
def test_operation_failure_code_is_bounded_ascii_machine_code(failure_code: str) -> None:
    """工作器异常文本不能未经映射进入稳定状态输出。"""

    with pytest.raises(KnowledgeContractError, match="ASCII 机器码"):
        _status(state=OperationStateV1.FAILED_TERMINAL, failure_code=failure_code)


class _Transaction:
    """记录同一事务中的捕获与应用顺序。"""

    def __init__(self, record: AdministrativeOperationRecordV1, capture: BackupInventoryCaptureV1) -> None:
        self.record = record
        self.capture = capture
        self.events: list[str] = []
        self.apply_calls: list[tuple[AdministrativeCommandRequestV1, int, VerifiedBackupInventoriesV1 | None]] = []

    async def capture_backup_inventory(self, operation_ref: str) -> BackupInventoryCaptureV1:
        self.events.append("capture")
        assert operation_ref == _OPERATION_REF
        return self.capture

    async def read_backup_import_manifests(self, operation_ref: str) -> BackupImportManifestsV1:
        """本夹具不模拟备份来源封存，误调用必须明确失败。

        参数:
            operation_ref（str）表示测试中的备份操作；本夹具不伪造其实际持久包读取。

        返回:
            BackupImportManifestsV1: 本夹具始终抛错，不产生原包字节的假证明。
        """
        raise NotImplementedError("backup source sealing is outside this fixture")

    async def apply_administrative_command(
        self,
        request: AdministrativeCommandRequestV1,
        *,
        caller_uid: int,
        verified_backup_inventories: VerifiedBackupInventoriesV1 | None,
        model_binding: TaskModelBinding | None = None,
        authority: ManagementAccessContextV1 | None = None,
    ) -> AdministrativeOperationRecordV1:
        assert authority is None
        assert model_binding is None
        self.events.append("apply")
        self.apply_calls.append((request, caller_uid, verified_backup_inventories))
        return self.record

    async def read_evaluation_model_binding(self, operation_ref: str, request_digest: bytes) -> TaskModelBinding | None:
        """普通控制事务夹具不受理评测。"""
        raise AssertionError("此夹具不应读取评测模型快照")


class _Repository:
    """记录事务选择和只读端口。"""

    def __init__(self, record: AdministrativeOperationRecordV1, status: OperationStatusV1) -> None:
        self.status = status
        self.transaction_port = _Transaction(record, _capture())
        self.transaction_calls: list[ControlTransactionIsolationV1] = []
        self.read_calls: list[str] = []

    @asynccontextmanager
    async def transaction(
        self,
        isolation: ControlTransactionIsolationV1,
    ) -> AsyncIterator[_Transaction]:
        self.transaction_calls.append(isolation)
        yield self.transaction_port

    async def read_management_page(self, query: ManagementQueryV1) -> ManagementCatalogV1:
        raise AssertionError(f"控制服务事务测试不应读取管理目录：{query!r}")

    async def read_operation_status(
        self, operation_ref: str, *, authority: ManagementAccessContextV1 | None = None,
    ) -> OperationStatusV1:
        assert authority is None
        self.read_calls.append(operation_ref)
        return self.status

    async def read_operation_follow_up(self, operation_ref: str) -> OperationFollowUpV1:
        """普通命令夹具不包含后台待办。"""
        return OperationFollowUpV1(operation_ref, (), False)


def _repository(
    request: AdministrativeCommandRequestV1,
    *,
    status: OperationStatusV1 | None = None,
) -> _Repository:
    """建立返回指定身份的内存仓储。"""

    del request
    selected_status = status or _status()
    return _Repository(
        AdministrativeOperationRecordV1(status=selected_status),
        selected_status,
    )


def test_product_rejects_unsupported_space_use_before_opening_a_transaction() -> None:
    """通用命令可表达合成用途；平台控制入口按受信策略拒绝，不以声明自授产品能力。"""
    request = AdministrativeCommandRequestV1(
        operation_ref=_OPERATION_REF, command_type=AdministrativeCommandTypeV1.SPACE_REGISTER,
        space_ref=None, expected_access_revision=None,
        payload=SpaceRegisterPayloadV1(KnowledgeAudienceKindV1.PLATFORM_PUBLIC, None, "synthetic_research"),
    )
    repository = _repository(request)
    service = KnowledgeControlService(repository, use_policy=GENERAL_KNOWLEDGE_POLICY_V1)
    with pytest.raises(KnowledgeContractError, match="knowledge_use_context_unsupported"):
        asyncio.run(service.accept(request, caller_uid=10031))
    assert repository.transaction_calls == []


def test_accept_active_command_uses_read_committed_control_transaction() -> None:
    """当前具备应用链的命令只写控制仓储。"""

    request = _request()
    repository = _repository(request)

    status = asyncio.run(
        KnowledgeControlService(repository, use_policy=GENERAL_KNOWLEDGE_POLICY_V1).accept(
            request,
            caller_uid=10031,
        )
    )

    assert status is repository.status
    assert repository.transaction_calls == [ControlTransactionIsolationV1.READ_COMMITTED]
    assert repository.transaction_port.events == ["apply"]
    assert repository.transaction_port.apply_calls == [(request, 10031, None)]


def test_evaluation_replay_uses_original_binding_before_instance_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    """已受理评测重放不再读取最新配置；恢复的输入和首次受理参数保持相同。"""
    async def scenario() -> None:
        request = replace(_request(), command_type=AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_EVALUATE,
                          payload=KnowledgeVersionEvaluatePayloadV1(_OTHER_OPERATION_REF, 1, _SPACE_REF, _SHA256))
        status = _status(command_type=OperationCommandTypeV1.KNOWLEDGE_VERSION_EVALUATE)
        repository = _repository(request, status=status)
        generation = initial_model_generations()[2]
        binding = TaskModelBinding("test-model", "test_v1", "config_test", "resource_test", 300, 1, 1, generation)
        read_binding = AsyncMock(side_effect=(None, binding))
        apply = AsyncMock(return_value=repository.transaction_port.record)
        monkeypatch.setattr(repository.transaction_port, "read_evaluation_model_binding", read_binding, raising=False)
        monkeypatch.setattr(repository.transaction_port, "apply_administrative_command", apply)
        resolve = AsyncMock(return_value=binding)

        @asynccontextmanager
        async def acquire_model() -> AsyncIterator[TaskModelBinding]:
            yield await resolve()
        service = KnowledgeControlService(
            repository, resolve_model=acquire_model, use_policy=GENERAL_KNOWLEDGE_POLICY_V1
        )
        assert await service.accept(request, caller_uid=10031) == status
        resolve.side_effect = RuntimeError("最新配置不可用不应影响已受理重放")
        assert await service.accept(request, caller_uid=10031) == status
        resolve.assert_awaited_once_with()
        assert all(call.kwargs["model_binding"] == binding for call in apply.await_args_list)
        read_binding.assert_awaited_with(request.operation_ref, request.request_digest)

    asyncio.run(scenario())


def test_backup_create_is_unavailable_before_repository_access() -> None:
    """没有完整备份制品链时不得把领域 DTO 暴露为可执行应用路由。"""

    request = _backup_request()
    repository = _repository(request, status=_backup_status())
    with pytest.raises(RuntimeError, match="administrative_command_unavailable"):
        asyncio.run(
            KnowledgeControlService(repository, use_policy=GENERAL_KNOWLEDGE_POLICY_V1).accept(
                request, caller_uid=10031
            )
        )
    assert repository.transaction_calls == []


@pytest.mark.parametrize("mismatch", ("operation", "command", "space"))
def test_accept_rejects_repository_identity_mismatch(mismatch: str) -> None:
    """仓储不得替换操作、命令或空间身份。"""

    request = _request()
    status = _status(
        operation_ref=_OTHER_OPERATION_REF if mismatch == "operation" else _OPERATION_REF,
        command_type=(
            OperationCommandTypeV1.SOURCE_REVOKE if mismatch == "command" else OperationCommandTypeV1.SPACE_CLOSE
        ),
        space_ref=_OTHER_SPACE_REF if mismatch == "space" else _SPACE_REF,
    )
    repository = _repository(request, status=status)
    with pytest.raises(ControlRepositoryIntegrityError):
        asyncio.run(
            KnowledgeControlService(repository, use_policy=GENERAL_KNOWLEDGE_POLICY_V1).accept(
                request,
                caller_uid=10031,
            )
        )


@pytest.mark.parametrize("matching", (True, False))
def test_read_status_calls_only_read_port_and_never_opens_write_transaction(matching: bool) -> None:
    """只读状态查询不打开写事务，身份损坏使用读取失败合同。"""

    request = _request()
    repository = _repository(
        request, status=_status(operation_ref=_OPERATION_REF if matching else _OTHER_OPERATION_REF)
    )
    if matching:
        status = asyncio.run(
            KnowledgeControlService(repository, use_policy=GENERAL_KNOWLEDGE_POLICY_V1).read_status(
                _OPERATION_REF
            )
        )
        assert status is repository.status
    else:
        from knowledge_base.ports.errors import (
            KnowledgeReadError,
            KnowledgeReadFailureV1,
        )

        with pytest.raises(KnowledgeReadError) as failed:
            asyncio.run(
                KnowledgeControlService(repository, use_policy=GENERAL_KNOWLEDGE_POLICY_V1).read_status(
                    _OPERATION_REF
                )
            )
        assert failed.value.reason is KnowledgeReadFailureV1.INTEGRITY_FAILED
    assert repository.read_calls == [_OPERATION_REF]
    assert repository.transaction_calls == []


@pytest.mark.parametrize("row_kind", ("missing", "columns", "state", "mapping", "datetime", "contract"))
def test_control_read_distinguishes_missing_and_corrupt_rows(
    monkeypatch: pytest.MonkeyPatch,
    row_kind: str,
) -> None:
    """真实 repository 公共入口将缺行映射为 not_found，坏行一律失败关闭而不假装缺行。"""
    import knowledge_base.adapters.postgres.control as adapter
    from knowledge_base.ports.errors import (
        KnowledgeReadError,
        KnowledgeReadFailureV1,
    )

    row = list(_adapter_rows(backup=False)[1])
    if row_kind == "columns":
        row.pop()
    elif row_kind == "state":
        row[3] = "unknown-state"
    elif row_kind == "mapping":
        row[8] = []
    elif row_kind == "datetime":
        row[6] = "not-time"
    elif row_kind == "contract":
        row[0] = "invalid-reference"
    connection = _AsyncConnection([] if row_kind == "missing" else [tuple(row)])

    @asynccontextmanager
    async def transaction() -> AsyncIterator[None]:
        """只隔离真实数据库事务，保留 repository 的 SQL、行解码和错误边界。"""
        yield

    @asynccontextmanager
    async def open_connection(
        *_args: object, **_kwargs: object
    ) -> AsyncIterator[AsyncPostgresTransactionConnectionPort]:
        """将最后驱动连接边界替换为原有记录连接。"""
        # 故障注入替身：记录连接只提供行解码用例所需的驱动读口。
        # 故障注入替身：仅在提交退出阶段抛出原连接错误，保留受测事务接口。
        yield cast(AsyncPostgresTransactionConnectionPort, connection)

    monkeypatch.setattr(connection, "transaction", transaction)
    monkeypatch.setattr(adapter, "open_postgres_async_transaction_connection", open_connection)
    with pytest.raises(KnowledgeReadError) as failed:
        asyncio.run(PostgresControlOperationRepository().read_operation_status(_OPERATION_REF))
    assert failed.value.reason is (
        KnowledgeReadFailureV1.NOT_FOUND if row_kind == "missing" else KnowledgeReadFailureV1.INTEGRITY_FAILED
    )


@pytest.mark.parametrize("command", (False, True))
@pytest.mark.parametrize("failure", (
    "unavailable", "statement", "rejected", "access_denied", "cancel", "program", "application",
))
def test_control_repository_preserves_failure_stage_and_unknown_exceptions(
    monkeypatch: pytest.MonkeyPatch,
    command: bool,
    failure: str,
) -> None:
    """公共连接及提交退出转换已知错误；取消、未知程序和应用一致性错误保持原对象。"""
    import knowledge_base.adapters.postgres.control as adapter
    from knowledge_base.adapters.postgres.contract import (
        PostgresConnectionError,
        PostgresStatementExecutionError,
        PostgresStatementRejectedError,
    )
    from knowledge_base.ports.errors import (
        KnowledgeCommandError,
        KnowledgeCommandFailureV1,
        KnowledgeReadError,
        KnowledgeReadFailureV1,
    )

    errors: dict[str, BaseException] = {
        "unavailable": PostgresConnectionError("private-driver-detail"),
        "statement": PostgresStatementExecutionError("40001"),
        "rejected": PostgresStatementRejectedError("knowledge_version_state_conflict"),
        "access_denied": PostgresStatementRejectedError("management_access_denied"),
        "cancel": asyncio.CancelledError(),
        "program": RuntimeError("program-error"),
        "application": ControlRepositoryIntegrityError("application-error"),
    }
    error = errors[failure]
    connection = _AsyncConnection([])

    @asynccontextmanager
    async def transaction() -> AsyncIterator[None]:
        """在提交退出处注入错误，不能仅覆盖进入连接时的失败。"""
        yield
        raise error

    @asynccontextmanager
    async def open_connection(
        *_args: object, **_kwargs: object
    ) -> AsyncIterator[AsyncPostgresTransactionConnectionPort]:
        """命令在提交退出失败，读取在连接进入失败；其余路径保持真实公共 wrapper。"""
        if not command:
            raise error
        # 故障注入替身：仅在提交退出阶段抛出原连接错误，保留受测事务接口。
        yield cast(AsyncPostgresTransactionConnectionPort, connection)

    monkeypatch.setattr(connection, "transaction", transaction)
    monkeypatch.setattr(adapter, "open_postgres_async_transaction_connection", open_connection)

    async def invoke() -> None:
        """只调用实际公共 repository，不替换待测异常映射。"""
        repository = PostgresControlOperationRepository()
        if command:
            async with repository.transaction(ControlTransactionIsolationV1.READ_COMMITTED):
                pass
        else:
            await repository.read_operation_status(_OPERATION_REF)

    with pytest.raises(BaseException) as failed:
        asyncio.run(invoke())
    if failure in {"cancel", "program", "application"}:
        assert failed.value is error
    elif command:
        assert isinstance(failed.value, KnowledgeCommandError)
        assert (
            failed.value.reason
            is {
                "unavailable": KnowledgeCommandFailureV1.UNAVAILABLE,
                "statement": KnowledgeCommandFailureV1.EXECUTION_FAILED,
                "rejected": KnowledgeCommandFailureV1.REJECTED,
                "access_denied": KnowledgeCommandFailureV1.REJECTED,
            }[failure]
        )
        if failure in {"rejected", "access_denied"}:
            assert failed.value.failure_code == (
                "management_access_denied" if failure == "access_denied" else "knowledge_version_state_conflict"
            )
    else:
        assert isinstance(failed.value, KnowledgeReadError)
        assert failed.value.reason is {
            "unavailable": KnowledgeReadFailureV1.UNAVAILABLE,
            "access_denied": KnowledgeReadFailureV1.NOT_FOUND,
        }.get(failure, KnowledgeReadFailureV1.INTEGRITY_FAILED)


class _Migration:
    """返回调用方指定对象的迁移端口。"""

    def __init__(self, result: object) -> None:
        self.result = result
        self.calls: list[DatabaseMigrationBindingV1] = []

    async def migrate_database(self, binding: DatabaseMigrationBindingV1) -> DatabaseMigrationResultV1:
        self.calls.append(binding)
        # 故障注入替身：结果槽允许注入非法对象以验证服务的恢复分支。
        return cast(DatabaseMigrationResultV1, self.result)


@pytest.mark.parametrize("valid", (True, False), ids=("frozen-result", "foreign-result"))
def test_database_migration_service_accepts_only_frozen_result_type(valid: bool) -> None:
    """迁移服务只委托一次，并拒绝端口返回任意对象。"""

    result: object = (
        DatabaseMigrationResultV1(
            binding=_MIGRATION_BINDING,
            applied=False,
            catalog_identity_digest=_DIGEST,
            description_digest=b"d" * 32,
            description_changed_count=3,
        )
        if valid
        else object()
    )
    migration = _Migration(result)
    service = KnowledgeDatabaseMigrationService(migration, binding=_MIGRATION_BINDING)
    if valid:
        assert asyncio.run(service.migrate()) is result
    else:
        with pytest.raises(RuntimeError, match="非冻结结果"):
            asyncio.run(service.migrate())
    assert migration.calls == [_MIGRATION_BINDING]


@pytest.mark.parametrize(
    "other_binding",
    (
        pytest.param(replace(_MIGRATION_BINDING, ddl_sha256=_SHA256), id="ddl_sha256"),
        pytest.param(
            replace(_MIGRATION_BINDING, launcher_binding_record_digest=_SHA256),
            id="launcher_binding_record_digest",
        ),
        pytest.param(
            replace(_MIGRATION_BINDING, project_image_verification_record_digest=_SHA256),
            id="project_image_verification_record_digest",
        ),
        pytest.param(
            replace(_MIGRATION_BINDING, project_image_manifest_digest=_SHA256),
            id="project_image_manifest_digest",
        ),
    ),
)
def test_database_migration_service_rejects_result_bound_to_another_identity(
    other_binding: DatabaseMigrationBindingV1,
) -> None:
    """端口不能把换绑后的 DDL、镜像或宿主认证记录伪装成当前调用结果。"""

    migration = _Migration(
        DatabaseMigrationResultV1(
            binding=other_binding,
            applied=False,
            catalog_identity_digest=_DIGEST,
            description_digest=b"d" * 32,
            description_changed_count=3,
        )
    )
    service = KnowledgeDatabaseMigrationService(migration, binding=_MIGRATION_BINDING)

    with pytest.raises(RuntimeError, match="冻结绑定与调用不一致"):
        asyncio.run(service.migrate())
    assert migration.calls == [_MIGRATION_BINDING]


class _Scheduler:
    """记录固定内部调用与可信 UID。"""

    def __init__(self, result: InternalControlTaskResultV1) -> None:
        self.result = result
        self.calls: list[tuple[InternalScheduledInvocationV1, int]] = []

    async def run_fixed_due_command(
        self,
        invocation: InternalScheduledInvocationV1,
        *,
        caller_uid: int,
    ) -> InternalControlTaskResultV1:
        self.calls.append((invocation, caller_uid))
        return self.result


def _internal_result(command: InternalControlCommandV1) -> InternalControlTaskResultV1:
    """构造与固定调度命令同身份的合法结果。"""

    return InternalControlTaskResultV1(command=command, processed_count=2, result_digest=_DIGEST)


@pytest.mark.parametrize(
    ("command", "task_set"),
    (
        (InternalControlCommandV1.RUN_DUE, None),
        (InternalControlCommandV1.ACCESS_CHANGE_PUBLISH_DUE, InternalDueTaskSetV1.QDRANT_CONTROL),
        *(
            (command, None)
            for command in InternalControlCommandV1
            if command
            not in {
                InternalControlCommandV1.RUN_DUE,
                InternalControlCommandV1.ACCESS_CHANGE_PUBLISH_DUE,
            }
        ),
    ),
)
def test_internal_invocation_rejects_invalid_task_set_or_independent_route(
    command: InternalControlCommandV1,
    task_set: InternalDueTaskSetV1 | None,
) -> None:
    """未实现路由与不适用的任务集合在形成调用时即拒绝。"""

    with pytest.raises(KnowledgeContractError):
        InternalScheduledInvocationV1(command, task_set=task_set)


def test_run_due_preserves_invocation_and_trusted_uid() -> None:
    """固定调用在应用边界保持同一实例，可信 UID 独立传递给调度器。"""

    result = _internal_result(InternalControlCommandV1.RUN_DUE)
    scheduler = _Scheduler(result)
    invocation = InternalScheduledInvocationV1(
        InternalControlCommandV1.RUN_DUE, task_set=InternalDueTaskSetV1.QDRANT_CONTROL,
    )
    actual = asyncio.run(KnowledgeInternalControlService(scheduler).run(invocation, caller_uid=10034))
    assert actual is result
    assert scheduler.calls == [(invocation, 10034)]
    assert scheduler.calls[0][0] is invocation


def test_internal_service_rejects_scheduler_command_mismatch() -> None:
    """scheduler 返回其他命令结果时不得由应用服务代为改名。"""

    scheduler = _Scheduler(_internal_result(InternalControlCommandV1.ACCESS_CHANGE_PUBLISH_DUE))
    invocation = InternalScheduledInvocationV1(
        InternalControlCommandV1.RUN_DUE, task_set=InternalDueTaskSetV1.QDRANT_CONTROL,
    )
    with pytest.raises(RuntimeError, match="其他命令结果"):
        asyncio.run(KnowledgeInternalControlService(scheduler).run(invocation, caller_uid=10034))
    assert scheduler.calls == [(invocation, 10034)]


class _AsyncCursor:
    """从连接共享队列逐次返回受控函数结果。"""

    def __init__(self, connection: _AsyncConnection) -> None:
        self._connection = connection

    async def __aenter__(self) -> _AsyncCursor:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object,
    ) -> None:
        del exc_type, exc_value, traceback

    async def execute(
        self,
        query: str,
        params: tuple[object, ...] | None = None,
    ) -> None:
        self._connection.executions.append((query, params))

    async def fetchone(self) -> tuple[object, ...] | None:
        return self._connection.rows.pop(0) if self._connection.rows else None


class _AsyncConnection:
    """记录具体 PostgreSQL adapter 的 SQL 与参数序列。"""

    def __init__(self, rows: list[tuple[object, ...]]) -> None:
        self.rows = rows
        self.executions: list[tuple[str, tuple[object, ...] | None]] = []

    @property
    def autocommit(self) -> bool:
        return False

    def cursor(self) -> _AsyncCursor:
        return _AsyncCursor(self)

    def transaction(self) -> object:
        raise AssertionError("事务由 repository 外层拥有")


def _adapter_rows(*, backup: bool) -> list[tuple[object, ...]]:
    """构造 apply 六列和 read 十列结果。"""

    command = "backup.create.v1" if backup else "space.close.v1"
    space_ref = None if backup else _SPACE_REF
    return [
        (_OPERATION_REF, "accepted", None, None, _ACCEPTED_AT, None),
        (
            _OPERATION_REF,
            space_ref,
            command,
            "accepted",
            None,
            None,
            _ACCEPTED_AT,
            None,
            {},
            _COMPLETED_AT,
        ),
    ]


def _adapter_import_rows(*, persisted_digest: str) -> list[tuple[object, ...]]:
    """构造导入 apply 六列与包含数据库持久化摘要的状态十列。"""

    return [
        (_OPERATION_REF, "running", None, None, _ACCEPTED_AT, None),
        (
            _OPERATION_REF,
            _SPACE_REF,
            "import_package.accept.v1",
            "running",
            None,
            None,
            _ACCEPTED_AT,
            None,
            {"import_manifest_digest": persisted_digest},
            _COMPLETED_AT,
        ),
    ]


def test_postgres_adapter_non_build_binds_unrelated_internal_arguments_as_sql_null() -> None:
    """普通命令不携带备份上下文、构建请求或计算配置身份。"""

    connection = _AsyncConnection(_adapter_rows(backup=False))
    # 故障注入替身：connection 仅提供事务回滚测试所需方法。
    transaction = _PostgresControlTransaction(cast(AsyncPostgresTransactionConnectionPort, connection))
    request = _request()

    asyncio.run(
        transaction.apply_administrative_command(
            request,
            caller_uid=10031,
            verified_backup_inventories=None,
        )
    )

    apply_params = connection.executions[0][1]
    assert apply_params is not None and len(apply_params) == 15
    assert apply_params[-8:] == (None,) * 8
    assert "%s::jsonb, %s::jsonb" in connection.executions[0][0]


@pytest.mark.parametrize("persisted_digest", (_SHA256, "sha256:" + "cd" * 32))
def test_postgres_adapter_requires_import_manifest_database_readback(
    persisted_digest: str,
) -> None:
    """导入命令只接受从状态函数重新读取且与请求逐字相等的清单摘要。"""

    connection = _AsyncConnection(_adapter_import_rows(persisted_digest=persisted_digest))
    # 故障注入替身：connection 仅提供事务提交失败测试所需方法。
    transaction = _PostgresControlTransaction(cast(AsyncPostgresTransactionConnectionPort, connection))
    invocation = transaction.apply_administrative_command(
        _import_request(),
        caller_uid=10031,
        verified_backup_inventories=None,
    )
    if persisted_digest == _SHA256:
        record = asyncio.run(invocation)
        assert record.status.status_detail.to_json_object() == {"import_manifest_digest": _SHA256}
    else:
        with pytest.raises(KnowledgeControlAdapterError, match="import_manifest_operation_binding_invalid"):
            asyncio.run(invocation)


def test_postgres_adapter_backup_binds_context_and_three_raw_bytea_without_base64() -> None:
    """备份内部 JSON 只含摘要/截止时间，三份规范字节各走独立 bytea。"""

    connection = _AsyncConnection(_adapter_rows(backup=True))
    # 故障注入替身：connection 仅提供事务清理测试所需方法。
    transaction = _PostgresControlTransaction(cast(AsyncPostgresTransactionConnectionPort, connection))
    capture = _capture()
    artifact_inventory = _artifact_inventory(capture)
    verified = VerifiedBackupInventoriesV1.from_capture(capture, artifact_inventory)
    with pytest.raises(KnowledgeContractError, match="ArtifactInventoryV1 与捕获身份不一致"):
        VerifiedBackupInventoriesV1.from_capture(capture, {**artifact_inventory, "schema_version": True})

    asyncio.run(
        transaction.apply_administrative_command(
            _backup_request(),
            caller_uid=10031,
            verified_backup_inventories=verified,
        )
    )

    apply_params = connection.executions[0][1]
    assert apply_params is not None and len(apply_params) == 15
    internal_context = apply_params[7]
    assert isinstance(internal_context, str)
    assert "canonical_bytes" not in internal_context
    assert apply_params[8:] == (
        verified.space_inventory_canonical_bytes,
        verified.source_inventory_canonical_bytes,
        verified.artifact_inventory_canonical_bytes,
        None,
        None,
        None,
        None,
    )


def test_postgres_adapter_projects_material_policy_version_without_changing_request_identity() -> None:
    """SQL details 使用 JSON number，重放身份仍来自原始十进制字符串请求字节。"""
    import json

    request = AdministrativeCommandRequestV1(
        operation_ref=_OPERATION_REF,
        command_type=AdministrativeCommandTypeV1.MATERIAL_ACCESS_ASSIGN,
        space_ref=_SPACE_REF,
        expected_access_revision=7,
        payload=MaterialAccessAssignPayloadV1(
            material_ref=_OTHER_SPACE_REF,
            acl_policy_ref=_SPACE_REF,
            acl_policy_version=17,
        ),
    )
    original_canonical_bytes = request.canonical_bytes
    parsed = parse_canonical_administrative_request_v1(original_canonical_bytes)
    assert isinstance(parsed.payload, MaterialAccessAssignPayloadV1)
    assert parsed.payload.acl_policy_version == 17
    assert parsed.canonical_bytes == original_canonical_bytes
    assert parsed.request_digest == request.request_digest
    assert json.loads(original_canonical_bytes)["payload"]["acl_policy_version"] == "17"

    apply_row = (_OPERATION_REF, "accepted", None, None, _ACCEPTED_AT, None)
    status_row: tuple[object, ...] = (
        _OPERATION_REF,
        _SPACE_REF,
        AdministrativeCommandTypeV1.MATERIAL_ACCESS_ASSIGN.value,
        "accepted",
        None,
        None,
        _ACCEPTED_AT,
        None,
        {},
        _COMPLETED_AT,
    )
    connection = _AsyncConnection([apply_row, status_row, apply_row, status_row])
    # 故障注入替身：记录连接只提供 SQL 参数捕获与固定状态回读，以隔离驱动边界。
    transaction = _PostgresControlTransaction(cast(AsyncPostgresTransactionConnectionPort, connection))

    async def apply_same_request_twice() -> tuple[AdministrativeOperationRecordV1, AdministrativeOperationRecordV1]:
        first = await transaction.apply_administrative_command(
            parsed,
            caller_uid=10031,
            verified_backup_inventories=None,
        )
        second = await transaction.apply_administrative_command(
            parsed,
            caller_uid=10031,
            verified_backup_inventories=None,
        )
        return first, second

    first, second = asyncio.run(apply_same_request_twice())
    apply_calls = [
        params
        for query, params in connection.executions
        if "apply_administrative_command_v1" in query
    ]
    assert len(apply_calls) == 2
    assert apply_calls[0] == apply_calls[1]
    assert apply_calls[0] is not None
    assert apply_calls[0][3] == parsed.request_digest
    sql_payload_json = apply_calls[0][6]
    assert isinstance(sql_payload_json, str)
    sql_payload = json.loads(sql_payload_json)
    assert type(sql_payload["acl_policy_version"]) is int
    assert sql_payload["acl_policy_version"] == 17
    assert "\"acl_policy_version\":\"17\"" not in sql_payload_json
    assert original_canonical_bytes not in apply_calls[0]
    assert parsed.canonical_bytes == original_canonical_bytes
    assert parsed.request_digest == request.request_digest
    assert first == second


@pytest.mark.parametrize("header_bytes", (1_048_576, 1_048_577), ids=("limit", "over-limit"))
def test_preview_empty_page_enforces_header_byte_budget(
    monkeypatch: pytest.MonkeyPatch, header_bytes: int,
) -> None:
    """空材料页仍核规范头部字节；预算内保留原快照、空材料和空游标。"""
    from knowledge_base.adapters.postgres import preview
    from knowledge_base.application.preview import MaterialPreviewError

    source = {"source_label": ""}
    header: dict[str, object] = {"source": source, "directories": []}
    source["source_label"] = "x" * (header_bytes - len(canonical_json_bytes_v1(header)))
    assert len(canonical_json_bytes_v1(header)) == header_bytes
    connection = _AsyncConnection([(header,)])

    @asynccontextmanager
    async def transaction() -> AsyncIterator[None]:
        yield

    @asynccontextmanager
    async def open_connection(
        *_args: object, **_kwargs: object,
    ) -> AsyncIterator[AsyncPostgresTransactionConnectionPort]:
        yield cast(AsyncPostgresTransactionConnectionPort, connection)

    monkeypatch.setattr(connection, "transaction", transaction)
    monkeypatch.setattr(preview, "open_postgres_async_transaction_connection", open_connection)
    monkeypatch.setattr(preview, "_read_completed_at", AsyncMock(return_value=_COMPLETED_AT))
    catalog = preview.PostgresMaterialPreviewCatalogV1()
    if header_bytes > 1_048_576:
        with pytest.raises(MaterialPreviewError, match="^source_preview_invalid$"):
            asyncio.run(catalog.page(space_ref=_SPACE_REF, source_version_ref=_OTHER_SPACE_REF))
    else:
        page = asyncio.run(catalog.page(space_ref=_SPACE_REF, source_version_ref=_OTHER_SPACE_REF))
        assert page.observed_at == _COMPLETED_AT and page.header == header
        assert page.materials == () and page.next_after_ref is None


@pytest.mark.parametrize("boundary", ("preview", "definition", "run", "preparation", "run_commit"))
def test_knowledge_storage_failure_conversion_covers_real_read_and_commit_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    boundary: str,
) -> None:
    """各存储公共入口按实际阶段转换失败；评测收尾在提交退出断线仍保留未知提交语义。"""
    import importlib

    from knowledge_base.adapters.postgres.contract import PostgresConnectionError
    from knowledge_base.ports.errors import (
        KnowledgeCommandError,
        KnowledgeCommandFailureV1,
        KnowledgeReadError,
        KnowledgeReadFailureV1,
    )

    module = importlib.import_module(
        "knowledge_base.adapters.postgres."
        + {
            "preview": "preview",
            "definition": "evaluation_storage",
            "run": "evaluation_runs",
            "preparation": "evaluation_preparation",
            "run_commit": "evaluation_runs",
        }[boundary]
    )
    error = PostgresConnectionError("private-driver-detail")
    connection = _AsyncConnection([])

    @asynccontextmanager
    async def transaction() -> AsyncIterator[None]:
        yield
        raise error

    @asynccontextmanager
    async def open_connection(
        *_args: object,
        **_kwargs: object,
    ) -> AsyncIterator[AsyncPostgresTransactionConnectionPort]:
        if boundary != "run_commit":
            raise error
        # 故障注入替身：仅在提交退出阶段抛出原连接错误，保留受测事务接口。
        yield cast(AsyncPostgresTransactionConnectionPort, connection)

    monkeypatch.setattr(connection, "transaction", transaction)
    monkeypatch.setattr(module, "open_postgres_async_transaction_connection", open_connection)

    async def invoke() -> None:
        if boundary == "preview":
            await module.PostgresMaterialPreviewCatalogV1().source_version_for_material(
                space_ref=_SPACE_REF, material_ref=_OTHER_SPACE_REF,
            )
        elif boundary == "definition":
            await module.PostgresEvaluationDefinitionRepositoryV1().read_current(
                space_ref=_SPACE_REF, dataset_ref=_OPERATION_REF, organization_context_ref="organization",
            )
        elif boundary == "preparation":
            await module.PostgresEvaluationPreparationRepositoryV1().read(
                _OPERATION_REF, organization_context_ref="organization",
            )
        elif boundary == "run":
            await module.PostgresEvaluationRunRepositoryV1().read_run(
                space_ref=_SPACE_REF, run_ref=_OPERATION_REF, organization_context_ref="organization",
            )
        else:
            await module.PostgresEvaluationRunRepositoryV1().finish(
                space_ref=_SPACE_REF, run_ref=_OPERATION_REF,
                organization_context_ref="organization", failure_code=None,
            )

    with pytest.raises(KnowledgeCommandError if boundary == "run_commit" else KnowledgeReadError) as failed:
        asyncio.run(invoke())
    assert failed.value.__cause__ is error
    assert isinstance(failed.value, KnowledgeCommandError | KnowledgeReadError)
    assert failed.value.reason is (
        KnowledgeCommandFailureV1.UNAVAILABLE if boundary == "run_commit" else KnowledgeReadFailureV1.UNAVAILABLE
    )


@pytest.mark.parametrize("write", (False, True))
def test_evaluation_storage_authorization_rejection_keeps_domain_permission_semantics(
    monkeypatch: pytest.MonkeyPatch,
    write: bool,
) -> None:
    """读取与保存评阅共用的真实事务边界均保留撤权，不把权限变化降为503或修订409。"""
    import knowledge_base.adapters.postgres.evaluation_runs as adapter
    from agent_contracts.knowledge.primitives import KnowledgeContractError
    from knowledge_base.adapters.postgres.contract import PostgresStatementRejectedError

    rejection = PostgresStatementRejectedError("evaluation_object_access_unavailable")

    @asynccontextmanager
    async def open_connection(
        *_args: object,
        **_kwargs: object,
    ) -> AsyncIterator[AsyncPostgresTransactionConnectionPort]:
        if str(rejection):
            raise rejection
        # 故障注入替身：仅为 async context manager 保留连接类型，固定拒绝已在上方抛出。
        yield cast(AsyncPostgresTransactionConnectionPort, _AsyncConnection([]))

    monkeypatch.setattr(adapter, "open_postgres_async_transaction_connection", open_connection)

    async def invoke() -> None:
        async with adapter.PostgresEvaluationRunRepositoryV1()._transaction(write=write):
            raise AssertionError("denied content must not be read or written")

    with pytest.raises(KnowledgeContractError, match="evaluation_object_access_unavailable") as failed:
        asyncio.run(invoke())
    assert failed.value.__cause__ is rejection
