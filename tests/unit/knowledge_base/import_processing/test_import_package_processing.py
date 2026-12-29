"""验证 process-import-package 只按已提交操作引用处理固定导入包。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Coroutine, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from types import CoroutineType
from typing import Any, Never, TypedDict

import pytest

import knowledge_base.application.import_processing.operation_runner as runner_module
from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.adapters.execution.linux_launcher import _caller_source_for_family_v1
from knowledge_base.application.control.kbctl_runtime import (
    execute_kbctl_invocation_v1,
    parse_kbctl_invocation_v1,
)
from knowledge_base.application.control.local_launcher import (
    authorize_local_command_v1,
    build_local_command_plan_v1,
)
from knowledge_base.application.import_processing.operation_runner import (
    ImportOperationIntegrityError,
    ImportPackageProcessingService,
    ImportProcessingCapabilityUnavailable,
    ImportProcessingFailureWriteError,
    ImportProcessingHeartbeatError,
    ImportProcessingWorkerError,
    KnowledgeImportPackageParentRunner,
)
from knowledge_base.composition import build_kbctl_application_factory_v1
from knowledge_base.domain.build.build_broker import (
    ImportPackageIdentityContextBindingV1,
    KnowledgeBuildIdentityContextBindingV1,
)
from knowledge_base.domain.build.cas_publication import CasPublicationObjectV1
from knowledge_base.domain.execution.local_launcher import (
    LocalCommandFamilyV1,
    LocalLauncherFailure,
)
from knowledge_base.domain.execution.storage_capacity import StorageCapacitySnapshotV1, StorageCapacityUnavailable
from knowledge_base.domain.foundation.version import (
    KnowledgeContractBaselineV1,
    selected_knowledge_base_contract_version_v1,
)
from knowledge_base.domain.governance.control import (
    DatabaseMigrationBindingV1,
    ImportPackageProcessingInvocationV1,
    ImportPackageProcessingRequestV1,
    KbctlInvocationV1,
    LauncherInvocationV1,
    OperationCommandTypeV1,
    OperationStateV1,
    OperationStatusDetailV1,
    OperationStatusV1,
)
from knowledge_base.domain.import_processing.imports import ImmutableImportPackageV1
from knowledge_base.ports.control import (
    KbctlApplicationFactoryPort,
    LauncherRuntimeProvider,
)
from knowledge_base.ports.imports import (
    ImportClaimProcessorPort,
    ImportPackageHandlePort,
    ImportProcessingClaimLostError,
    ImportProcessingClaimV1,
    ImportProcessingClaimWindowV1,
    ImportProcessingSessionPort,
    ImportProcessingStageV1,
    ImportTerminalStateV1,
)
from knowledge_base.ports.local_launcher import (
    AuthenticatedLocalCallerV1,
    LocalCallerSourceV1,
)
from knowledge_base.ports.operation_authority import OperationAuthorityGuardPortV1, OperationAuthorityRevoked
from tests.unit.knowledge_base._storage_capacity_test_support import MutableStorageCapacityV1


async def _execute_arguments(
    arguments: tuple[str, ...],
    *,
    application_factory: KbctlApplicationFactoryPort,
    launcher: LauncherRuntimeProvider,
) -> str:
    """测试公开解析与已解析执行边界。"""

    return await execute_kbctl_invocation_v1(
        parse_kbctl_invocation_v1(arguments),
        application_factory=application_factory,
        launcher=launcher,
    )


_OPERATION_REF = "018f0a12-3456-7abc-8123-456789abcdef"
_OTHER_OPERATION_REF = "018f0a12-3457-7abc-8123-456789abcdef"
_SPACE_REF = "018f0a12-3458-7abc-8123-456789abcdef"
_OTHER_SPACE_REF = "018f0a12-3459-7abc-8123-456789abcdef"
_MANIFEST_DIGEST = "sha256:" + "a" * 64
_OTHER_MANIFEST_DIGEST = "sha256:" + "b" * 64
_PACKAGE_REF = "018f0a12-3460-7abc-8123-456789abcdef"
_CLAIM_REF = "018f0a12-3461-7abc-8123-456789abcdef"
_RESULT_DIGEST = b"r" * 32
_ACCEPTED_AT = datetime(2026, 8, 30, 8, 0, tzinfo=UTC)
_BASELINE = KnowledgeContractBaselineV1(
    selected_knowledge_base_contract_version_v1(),
    "sha256:" + "c" * 64,
    "sha256:" + "d" * 64,
)
_COMPLETED_AT = datetime(2026, 8, 30, 8, 1, tzinfo=UTC)
_CLAIM_EXPIRES_AT = datetime(2026, 8, 30, 8, 5, tzinfo=UTC)
_ARGUMENTS = ("internal", "process-import-package", "--operation-ref", _OPERATION_REF)


class _ClaimCall(TypedDict):
    """精确记录目录端口的领取参数。"""

    package: ImmutableImportPackageV1
    operation_ref: str
    claim_ref: str
    claim_expires_at: datetime


class _HeartbeatCall(TypedDict):
    """精确记录目录端口的续期参数。"""

    claim: ImportProcessingClaimV1
    claim_expires_at: datetime


class _FailureCall(TypedDict):
    """精确记录目录端口的失败写入参数。"""

    claim: ImportProcessingClaimV1
    terminal_state: ImportTerminalStateV1
    failure_codes: Sequence[str]


def _status(
    *,
    state: OperationStateV1,
    operation_ref: str = _OPERATION_REF,
    space_ref: str = _SPACE_REF,
    command_type: OperationCommandTypeV1 = OperationCommandTypeV1.IMPORT_PACKAGE_ACCEPT,
    manifest_digest: str | None = _MANIFEST_DIGEST,
) -> OperationStatusV1:
    """构造资料包接收操作的处理中状态或数据库结束状态。"""

    terminal = state in {
        OperationStateV1.SUCCEEDED,
        OperationStateV1.FAILED_RETRYABLE,
        OperationStateV1.FAILED_TERMINAL,
    }
    failed = state in {OperationStateV1.FAILED_RETRYABLE, OperationStateV1.FAILED_TERMINAL}
    detail: dict[str, object] = (
        {"import_manifest_digest": manifest_digest}
        if command_type is OperationCommandTypeV1.IMPORT_PACKAGE_ACCEPT and manifest_digest is not None
        else {}
    )
    detail["progress"] = {
        "phase": "completed" if terminal else "running", "needs_refresh": not terminal,
        "next_action": "none" if terminal else "wait", "next_attempt_at": None,
        "reason_code": None, "evaluation_run_ref": None, "task_types": [],
    }
    return OperationStatusV1(
        operation_ref=operation_ref,
        space_ref=space_ref,
        command_type=command_type,
        state=state,
        result_digest=_RESULT_DIGEST if terminal else None,
        failure_code="import_rejected" if failed else None,
        accepted_at=_ACCEPTED_AT,
        completed_at=_COMPLETED_AT if terminal else None,
        status_detail=OperationStatusDetailV1(detail),
        observed_at=_COMPLETED_AT,
    )


class _Repository:
    """依次提供执行前后的两次数据库状态。"""

    def __init__(self, *statuses: OperationStatusV1) -> None:
        self._statuses = list(statuses)
        self.calls: list[str] = []

    async def read_operation_status(self, operation_ref: str) -> OperationStatusV1:
        self.calls.append(operation_ref)
        return self._statuses.pop(0)


class _Runner:
    """记录窄父任务端口实际取得的数据库绑定身份。"""

    def __init__(self) -> None:
        self.calls: list[tuple[ImportPackageProcessingRequestV1, str, str]] = []
        self.dispatch_calls: list[ImportPackageIdentityContextBindingV1] = []

    async def launch(
        self,
        binding: ImportPackageIdentityContextBindingV1 | KnowledgeBuildIdentityContextBindingV1,
    ) -> None:
        assert isinstance(binding, ImportPackageIdentityContextBindingV1)
        self.dispatch_calls.append(binding)

    async def run_import_package(
        self,
        operation: ImportPackageProcessingRequestV1,
        *,
        space_ref: str,
        manifest_digest: str,
    ) -> None:
        self.calls.append((operation, space_ref, manifest_digest))


class _PackageHandle:
    """提供父编排所需的最小稳定包句柄。"""

    def __init__(self) -> None:
        self.package = ImmutableImportPackageV1(
            package_ref=_PACKAGE_REF,
            space_ref=_SPACE_REF,
            producer_identity_source="workbench",
            producer_ref="system:test",
            produced_at="2026-08-30T08:00:00.000000Z",
            manifest_digest=_MANIFEST_DIGEST,
            manifest_canonical_bytes=b"{}",
            manifest_digest_input_canonical_bytes=b"{}",
            objects=(),
            acl_policies=(),
            total_size_bytes=0,
        )
        self.verify_calls = 0

    def open_object(self, item: object) -> Never:
        del item
        raise AssertionError("父编排不得直接读取对象字节")

    def verify_tree_unchanged(self) -> None:
        self.verify_calls += 1


class _Inbox:
    """记录父编排是否只用数据库绑定的空间和摘要打开包。"""

    def __init__(self, handle: _PackageHandle) -> None:
        self.handle = handle
        self.calls: list[tuple[str, str]] = []

    @contextmanager
    def open_unique_package(self, *, space_ref: str, manifest_digest: str) -> Iterator[_PackageHandle]:
        self.calls.append((space_ref, manifest_digest))
        yield self.handle


class _ClaimWindowAuthority:
    """返回 ImportClaimWindowAuthorityPort 依据数据库时间签发的单次占用。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def issue(self, *, operation_ref: str, package_ref: str) -> ImportProcessingClaimWindowV1:
        self.calls.append((operation_ref, package_ref))
        return ImportProcessingClaimWindowV1(
            claim_ref=_CLAIM_REF,
            claim_expires_at=_CLAIM_EXPIRES_AT,
        )

    async def renew(self, *, claim: ImportProcessingClaimV1) -> ImportProcessingClaimWindowV1:
        del claim
        raise AssertionError("即时完成夹具不应等待续期")


class _ImportCatalog:
    """返回与本次占用逐字段一致的数据库领取记录。"""

    def __init__(self) -> None:
        self.claim_calls: list[_ClaimCall] = []
        self.fail_calls: list[_FailureCall] = []

    async def register_publication(
        self, *, claim: ImportProcessingClaimV1, objects: Sequence[CasPublicationObjectV1]
    ) -> None:
        raise AssertionError("父编排夹具不执行实际正文发布")

    async def claim(
        self,
        *,
        package: ImmutableImportPackageV1,
        operation_ref: str,
        claim_ref: str,
        claim_expires_at: datetime,
    ) -> ImportProcessingClaimV1:
        self.claim_calls.append(
            {
                "package": package,
                "operation_ref": operation_ref,
                "claim_ref": claim_ref,
                "claim_expires_at": claim_expires_at,
            }
        )
        return ImportProcessingClaimV1(
            space_ref=_SPACE_REF,
            import_package_ref=_PACKAGE_REF,
            processing_stage="identity_check",
            processing_revision=1,
            processing_claim_ref=_CLAIM_REF,
            processing_claim_expires_at=_CLAIM_EXPIRES_AT,
            processing_operation_ref=_OPERATION_REF,
        )

    async def heartbeat(
        self,
        *,
        claim: ImportProcessingClaimV1,
        claim_expires_at: datetime,
    ) -> ImportProcessingClaimV1:
        del claim, claim_expires_at
        raise AssertionError("父编排不代替具体处理器续期")

    async def advance(
        self,
        *,
        claim: ImportProcessingClaimV1,
        next_stage: ImportProcessingStageV1,
        claim_expires_at: datetime,
    ) -> ImportProcessingClaimV1:
        del claim, next_stage, claim_expires_at
        raise AssertionError("父编排不代替具体处理器推进阶段")

    async def fail(
        self,
        *,
        claim: ImportProcessingClaimV1,
        terminal_state: ImportTerminalStateV1,
        failure_codes: Sequence[str],
        diagnostics: Sequence[object] = (),
    ) -> None:
        self.fail_calls.append(
            {
                "claim": claim,
                "terminal_state": terminal_state,
                "failure_codes": failure_codes,
            }
        )

    async def commit(
        self,
        *,
        claim: ImportProcessingClaimV1,
        manifest_digest_input_canonical_bytes: bytes,
        acl_policy_validation_bytes: Sequence[Mapping[str, object]],
        object_results: Sequence[Mapping[str, object]],
    ) -> Mapping[str, object]:
        del (
            claim,
            manifest_digest_input_canonical_bytes,
            acl_policy_validation_bytes,
            object_results,
        )
        raise AssertionError("父编排不伪造目录提交结果")


class _ClaimProcessor:
    """记录具体处理器只取得已打开包和修订号会话。"""

    def __init__(self) -> None:
        self.calls: list[tuple[ImportPackageHandlePort, ImportProcessingSessionPort]] = []

    async def process(
        self,
        *,
        package: ImportPackageHandlePort,
        session: ImportProcessingSessionPort,
    ) -> None:
        self.calls.append((package, session))
        await session.fail(
            ImportTerminalStateV1.FAILED_RETRYABLE,
            ("test_processing_finished",),
        )


class _ClaimProcessorFactory:
    """为本次占用创建独立处理上下文。"""

    def __init__(self, processor: ImportClaimProcessorPort) -> None:
        self.processor = processor
        self.calls: list[tuple[str, str, str]] = []

    @asynccontextmanager
    async def open_unique_claim(
        self,
        *,
        operation_ref: str,
        package_ref: str,
        claim_ref: str,
    ) -> AsyncIterator[ImportClaimProcessorPort]:
        self.calls.append((operation_ref, package_ref, claim_ref))
        yield self.processor


class _ImportProcessingApplication:
    """记录 CLI 是否只选择资料导入应用分支。"""

    def __init__(self, status: OperationStatusV1) -> None:
        self.status = status
        self.calls: list[tuple[ImportPackageProcessingRequestV1, int]] = []

    async def run(
        self,
        operation: ImportPackageProcessingRequestV1,
        *,
        caller_uid: int,
    ) -> OperationStatusV1:
        self.calls.append((operation, caller_uid))
        return self.status


class _Factory:
    """其余构造分支被调用即使测试失败。"""

    def __init__(self, import_processing: _ImportProcessingApplication) -> None:
        self.import_processing = import_processing
        self.build_calls: list[str] = []

    def build_control(self) -> Never:
        raise AssertionError("process-import-package 不得构造行政控制服务")

    def build_database_migration(self, binding: DatabaseMigrationBindingV1) -> Never:
        del binding
        raise AssertionError("process-import-package 不得构造迁移服务")

    def build_internal_control(self) -> Never:
        raise AssertionError("process-import-package 不得复用无 payload scheduler")

    def build_import_package_processing(self) -> _ImportProcessingApplication:
        self.build_calls.append("import-package-processing")
        return self.import_processing

    def build_knowledge_version_build_processing(self) -> Never:
        raise AssertionError("process-import-package 不得构造知识版本构建任务")


class _Launcher:
    """注入已由宿主证明的 direct-root 调用身份字段。"""

    def __init__(self, caller_uid: int = 0) -> None:
        self.caller_uid = caller_uid
        self.calls: list[KbctlInvocationV1] = []

    async def resolve(self, invocation: KbctlInvocationV1) -> LauncherInvocationV1:
        self.calls.append(invocation)
        return LauncherInvocationV1(
            binding_id="knowledge-local-command-launcher",
            caller_uid=self.caller_uid,
            canonical_request_path=None,
            administrative_request=None,
            version_baseline=_BASELINE,
            database_migration_binding=None,
        )


def _direct_root() -> AuthenticatedLocalCallerV1:
    """构造已完成精确环境 handoff 的 root 身份。"""

    return AuthenticatedLocalCallerV1(
        source_code=LocalCallerSourceV1.DIRECT_ROOT,
        caller_uid=0,
        caller_gid=0,
        identity_code="verified_direct_root_exact_environment",
        facts_digest="sha256:" + "c" * 64,
    )


def _sudo_operator() -> AuthenticatedLocalCallerV1:
    """构造合法人工 operator，用于证明其不能进入内部资料导入。"""

    return AuthenticatedLocalCallerV1(
        source_code=LocalCallerSourceV1.SUDO_OPERATOR,
        caller_uid=1000,
        caller_gid=1000,
        identity_code="verified_sudo_parent_and_sudo_environment_posix_uid",
        facts_digest="sha256:" + "d" * 64,
    )


def test_import_package_processing_has_one_input() -> None:
    """调用者只能选择 operation_ref；运行布局由装配与执行器负责。"""

    operation = ImportPackageProcessingRequestV1(_OPERATION_REF)

    assert operation.operation_ref == _OPERATION_REF


@pytest.mark.parametrize(
    ("claim_ref", "claim_expires_at"),
    (
        ("550e8400-e29b-41d4-a716-446655440000", _CLAIM_EXPIRES_AT),
        (_CLAIM_REF, datetime(2026, 8, 30, 8, 5)),
    ),
)
def test_processing_claim_window_rejects_non_uuid7_or_non_utc_identity(
    claim_ref: str,
    claim_expires_at: datetime,
) -> None:
    """任务目录创建前即拒绝可换绑的占用引用或本地墙钟。"""

    with pytest.raises(KnowledgeContractError):
        ImportProcessingClaimWindowV1(
            claim_ref=claim_ref,
            claim_expires_at=claim_expires_at,
        )


def test_parser_and_launcher_keep_process_import_package_exact_and_direct_root_only() -> None:
    """精确 CLI 形成正式命令族；operator 在任何宿主副作用前被拒绝。"""

    invocation = parse_kbctl_invocation_v1(_ARGUMENTS)
    assert isinstance(invocation, ImportPackageProcessingInvocationV1)
    assert invocation.operation.operation_ref == _OPERATION_REF

    plan = build_local_command_plan_v1(_ARGUMENTS)
    assert plan.arguments == _ARGUMENTS
    assert plan.command_family is LocalCommandFamilyV1.IMPORT_PACKAGE_PROCESSING
    assert json.loads(plan.invocation_canonical_bytes) == {
        "operation_ref": _OPERATION_REF,
        "route": "import-package-processing",
    }
    assert authorize_local_command_v1(plan, _direct_root()) == 0
    assert (
        _caller_source_for_family_v1(LocalCommandFamilyV1.IMPORT_PACKAGE_PROCESSING) is LocalCallerSourceV1.DIRECT_ROOT
    )
    with pytest.raises(LocalLauncherFailure, match="caller_not_permitted"):
        authorize_local_command_v1(plan, _sudo_operator())


@pytest.mark.parametrize(
    "extra",
    (
        ("--path", "/tmp/package"),
        ("--payload", "{}"),
        ("--worker-service", "kb-parser-once"),
        ("--container", "arbitrary"),
        ("--network", "host"),
    ),
)
def test_import_package_processing_rejects_all_caller_runtime_parameters(extra: tuple[str, str]) -> None:
    """路径、payload、worker、容器和网络均不能进入类型化 DTO。"""

    with pytest.raises(KnowledgeContractError):
        parse_kbctl_invocation_v1((*_ARGUMENTS, *extra))


def test_cli_selects_only_import_processing_application_and_returns_database_status() -> None:
    """资料导入命令不构造 scheduler，并呈现父任务完成后的数据库操作结束状态。"""

    final_status = _status(state=OperationStateV1.SUCCEEDED)
    import_processing = _ImportProcessingApplication(final_status)
    factory = _Factory(import_processing)
    launcher = _Launcher()

    output = asyncio.run(
        _execute_arguments(
            _ARGUMENTS,
            application_factory=factory,
            launcher=launcher,
        )
    )

    assert json.loads(output)["state"] == "succeeded"
    assert factory.build_calls == ["import-package-processing"]
    assert import_processing.calls == [(ImportPackageProcessingRequestV1(_OPERATION_REF), 0)]
    assert len(launcher.calls) == 1


@pytest.mark.parametrize("after_state", (
    OperationStateV1.ACCEPTED, OperationStateV1.RUNNING, OperationStateV1.SUCCEEDED,
    OperationStateV1.FAILED_RETRYABLE, OperationStateV1.FAILED_TERMINAL,
))
def test_service_reads_database_before_and_after_run_for_same_manifest(after_state: OperationStateV1) -> None:
    """真实进度不混入清单身份；ACK 后原样返回状态，父领取晚于回查时不误拒或二次派发。"""

    before = _status(state=OperationStateV1.ACCEPTED)
    after = _status(state=after_state)
    repository = _Repository(before, after)
    runner = _Runner()
    operation = ImportPackageProcessingRequestV1(_OPERATION_REF)

    actual = asyncio.run(
        ImportPackageProcessingService(repository, runner).run(
            operation,
            caller_uid=0,
        )
    )

    assert actual is after
    assert repository.calls == [_OPERATION_REF, _OPERATION_REF]
    assert runner.dispatch_calls == [
        ImportPackageIdentityContextBindingV1(
            operation_ref=_OPERATION_REF,
            space_ref=_SPACE_REF,
            manifest_digest=_MANIFEST_DIGEST,
        )
    ]


@pytest.mark.parametrize(
    "before",
    (
        _status(state=OperationStateV1.ACCEPTED, operation_ref=_OTHER_OPERATION_REF),
        _status(
            state=OperationStateV1.ACCEPTED,
            command_type=OperationCommandTypeV1.SPACE_CLOSE,
            manifest_digest=None,
        ),
        _status(state=OperationStateV1.RUNNING),
        _status(state=OperationStateV1.ACCEPTED, manifest_digest=None),
    ),
)
def test_service_rejects_unbound_or_nonstartable_operation_before_runner(
    before: OperationStatusV1,
) -> None:
    """错误操作、命令、状态或缺失摘要不得触达资料导入父任务。"""

    runner = _Runner()
    with pytest.raises(ImportOperationIntegrityError):
        asyncio.run(
            ImportPackageProcessingService(_Repository(before), runner).run(
                ImportPackageProcessingRequestV1(_OPERATION_REF),
                caller_uid=0,
            )
        )
    assert runner.dispatch_calls == []


@pytest.mark.parametrize(
    "after",
    (
        _status(state=OperationStateV1.SUCCEEDED, space_ref=_OTHER_SPACE_REF),
        _status(state=OperationStateV1.SUCCEEDED, manifest_digest=_OTHER_MANIFEST_DIGEST),
    ),
)
def test_service_rejects_missing_terminal_or_post_run_identity_change(after: OperationStatusV1) -> None:
    """父任务不能把未完成状态或换绑后的身份当作有效结束状态。"""

    runner = _Runner()
    with pytest.raises(ImportOperationIntegrityError):
        asyncio.run(
            ImportPackageProcessingService(
                _Repository(_status(state=OperationStateV1.ACCEPTED), after),
                runner,
            ).run(
                ImportPackageProcessingRequestV1(_OPERATION_REF),
                caller_uid=0,
            )
        )
    assert len(runner.dispatch_calls) == 1


def test_service_rejects_non_root_before_database_read() -> None:
    """应用服务本身再次核对 direct-root，不依赖 CLI 单点授权。"""

    repository = _Repository(_status(state=OperationStateV1.ACCEPTED))
    with pytest.raises(KnowledgeContractError, match="direct-root"):
        asyncio.run(
            ImportPackageProcessingService(repository, _Runner()).run(
                ImportPackageProcessingRequestV1(_OPERATION_REF),
                caller_uid=10031,
            )
        )
    assert repository.calls == []


class _OperationAuthority:
    """记录身份复核位置；单元场景的当前主体仍有效。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def verify(self, operation_ref: str) -> None:
        self.calls.append(operation_ref)


def test_parent_runner_claims_unique_package_before_opening_one_claim_processor() -> None:
    """父编排只把数据库绑定清单和新占用交给一次独立处理环境。"""

    handle = _PackageHandle()
    inbox = _Inbox(handle)
    catalog = _ImportCatalog()
    claim_window_authority = _ClaimWindowAuthority()
    processor = _ClaimProcessor()
    processor_factory = _ClaimProcessorFactory(processor)
    operation = ImportPackageProcessingRequestV1(_OPERATION_REF)
    authority = _OperationAuthority()

    asyncio.run(
        KnowledgeImportPackageParentRunner(
            storage_capacity=MutableStorageCapacityV1(),
            inbox=inbox,
            catalog=catalog,
            claim_window_authority=claim_window_authority,
            processor_factory=processor_factory,
            operation_authority=authority,
        ).run_import_package(
            operation,
            space_ref=_SPACE_REF,
            manifest_digest=_MANIFEST_DIGEST,
        )
    )

    assert inbox.calls == [(_SPACE_REF, _MANIFEST_DIGEST)]
    assert claim_window_authority.calls == [(_OPERATION_REF, _PACKAGE_REF)]
    assert len(catalog.claim_calls) == 1
    assert catalog.claim_calls[0] == {
        "package": handle.package,
        "operation_ref": _OPERATION_REF,
        "claim_ref": _CLAIM_REF,
        "claim_expires_at": _CLAIM_EXPIRES_AT,
    }
    assert processor_factory.calls == [(_OPERATION_REF, _PACKAGE_REF, _CLAIM_REF)]
    assert len(processor.calls) == 1
    assert authority.calls == []  # 直接失败收尾不能因账号失权而阻断清理。
    assert processor.calls[0][0] is handle
    assert processor.calls[0][1].current_claim.processing_claim_ref == _CLAIM_REF
    assert catalog.fail_calls[0]["claim"].processing_revision == 1
    assert handle.verify_calls == 2


class _RenewingClaimWindowAuthority(_ClaimWindowAuthority):
    """为每次测试续期返回更晚三十秒的数据库截止时间。"""

    def __init__(self) -> None:
        super().__init__()
        self.renew_calls: list[ImportProcessingClaimV1] = []

    async def renew(self, *, claim: ImportProcessingClaimV1) -> ImportProcessingClaimWindowV1:
        self.renew_calls.append(claim)
        return ImportProcessingClaimWindowV1(
            claim_ref=claim.processing_claim_ref,
            claim_expires_at=claim.processing_claim_expires_at + timedelta(seconds=30),
        )


class _HeartbeatCatalog(_ImportCatalog):
    """按测试模式返回下一修订号、错误修订号或数据库异常。"""

    def __init__(self, mode: str = "success") -> None:
        super().__init__()
        self.mode = mode
        self.heartbeat_calls: list[_HeartbeatCall] = []
        self.heartbeat_seen = asyncio.Event()

    async def heartbeat(
        self,
        *,
        claim: ImportProcessingClaimV1,
        claim_expires_at: datetime,
    ) -> ImportProcessingClaimV1:
        self.heartbeat_calls.append(
            {
                "claim": claim,
                "claim_expires_at": claim_expires_at,
            }
        )
        self.heartbeat_seen.set()
        if self.mode in {"error", "lost"}:
            raise RuntimeError("database_heartbeat_failed")
        revision_delta = 2 if self.mode == "wrong_revision" else 1
        return ImportProcessingClaimV1(
            space_ref=claim.space_ref,
            import_package_ref=claim.import_package_ref,
            processing_stage=claim.processing_stage,
            processing_revision=claim.processing_revision + revision_delta,
            processing_claim_ref=claim.processing_claim_ref,
            processing_claim_expires_at=claim_expires_at,
            processing_operation_ref=claim.processing_operation_ref,
        )

    async def fail(
        self,
        *,
        claim: ImportProcessingClaimV1,
        terminal_state: ImportTerminalStateV1,
        failure_codes: Sequence[str],
        diagnostics: Sequence[object] = (),
    ) -> None:
        self.fail_calls.append(
            {
                "claim": claim,
                "terminal_state": terminal_state,
                "failure_codes": failure_codes,
            }
        )
        if self.mode == "lost":
            raise ImportProcessingClaimLostError("database_claim_lost")
        if self.mode == "write_error":
            raise RuntimeError("database_unavailable")


class _HeartbeatThenFinishProcessor:
    """等待一次数据库续期后，用新修订号写入最终状态。"""

    def __init__(self, heartbeat_seen: asyncio.Event) -> None:
        self._heartbeat_seen = heartbeat_seen

    async def process(
        self,
        *,
        package: object,
        session: ImportProcessingSessionPort,
    ) -> None:
        del package
        await self._heartbeat_seen.wait()
        await session.fail(
            ImportTerminalStateV1.FAILED_RETRYABLE,
            ("test_processing_finished",),
        )


class _CancelableProcessor:
    """保持运行直到父任务因续期异常取消它。"""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.canceled = False

    async def process(
        self,
        *,
        package: object,
        session: ImportProcessingSessionPort,
    ) -> None:
        del package, session
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.canceled = True
            raise


class _FailingProcessor:
    """模拟处理器自身在写最终状态前异常退出。"""

    async def process(
        self,
        *,
        package: object,
        session: ImportProcessingSessionPort,
    ) -> None:
        del package, session
        raise RuntimeError("processor_failed")


def _run_parent(
    *,
    catalog: _ImportCatalog,
    claim_window_authority: _ClaimWindowAuthority,
    processor: ImportClaimProcessorPort,
    storage_capacity: MutableStorageCapacityV1 | None = None,
    operation_authority: OperationAuthorityGuardPortV1 | None = None,
) -> None:
    """用同一份稳定资料包运行一个父任务测试场景。"""

    asyncio.run(
        KnowledgeImportPackageParentRunner(
            storage_capacity=storage_capacity or MutableStorageCapacityV1(),
            inbox=_Inbox(_PackageHandle()),
            catalog=catalog,
            claim_window_authority=claim_window_authority,
            processor_factory=_ClaimProcessorFactory(processor),
            operation_authority=operation_authority or _OperationAuthority(),
        ).run_import_package(
            ImportPackageProcessingRequestV1(_OPERATION_REF),
            space_ref=_SPACE_REF,
            manifest_digest=_MANIFEST_DIGEST,
        )
    )


def test_parent_heartbeat_updates_revision_used_by_processor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """长阶段定时续期，处理器结束时只能使用续期后的修订号。"""

    monkeypatch.setattr(runner_module, "_IMPORT_HEARTBEAT_INTERVAL_SECONDS", 0.01)
    catalog = _HeartbeatCatalog()
    authority = _RenewingClaimWindowAuthority()

    _run_parent(
        catalog=catalog,
        claim_window_authority=authority,
        processor=_HeartbeatThenFinishProcessor(catalog.heartbeat_seen),
    )

    assert [claim.processing_revision for claim in authority.renew_calls] == [1]
    assert catalog.heartbeat_calls[0]["claim"].processing_revision == 1
    assert catalog.fail_calls[0]["claim"].processing_revision == 2


@pytest.mark.parametrize("heartbeat_mode", ("error", "wrong_revision"))
def test_heartbeat_error_or_revision_conflict_cancels_processor_and_records_failure(
    monkeypatch: pytest.MonkeyPatch,
    heartbeat_mode: str,
) -> None:
    """数据库异常或错误修订号都必须取消仍在运行的处理器。"""

    monkeypatch.setattr(runner_module, "_IMPORT_HEARTBEAT_INTERVAL_SECONDS", 0.01)
    catalog = _HeartbeatCatalog(heartbeat_mode)
    authority = _RenewingClaimWindowAuthority()
    processor = _CancelableProcessor()

    with pytest.raises(ImportProcessingHeartbeatError, match="import_heartbeat_task_failed"):
        _run_parent(
            catalog=catalog,
            claim_window_authority=authority,
            processor=processor,
        )

    assert processor.canceled
    assert len(catalog.heartbeat_calls) == 1
    assert catalog.fail_calls[0]["claim"].processing_revision == 1
    assert catalog.fail_calls[0]["failure_codes"] == ("import_processing_heartbeat_failed",)


def test_processor_exception_cancels_heartbeat_and_records_retryable_failure() -> None:
    """处理器异常不能留下后台续期任务或正在处理状态。"""

    catalog = _ImportCatalog()
    with pytest.raises(ImportProcessingWorkerError, match="import_processor_task_failed"):
        _run_parent(
            catalog=catalog,
            claim_window_authority=_ClaimWindowAuthority(),
            processor=_FailingProcessor(),
        )

    assert catalog.fail_calls[0]["claim"].processing_revision == 1
    assert catalog.fail_calls[0]["failure_codes"] == ("import_processing_worker_failed",)


@pytest.mark.parametrize("raise_error", (False, True))
def test_invalid_processor_start_records_failure_before_returning(
    monkeypatch: pytest.MonkeyPatch,
    raise_error: bool,
) -> None:
    """同步抛错或返回非协程都必须结束已领取的数据库状态。"""

    catalog = _ImportCatalog()
    processor = _ClaimProcessor()

    def invalid_process(
        *,
        package: ImportPackageHandlePort,
        session: ImportProcessingSessionPort,
    ) -> object:
        del package, session
        if raise_error:
            raise RuntimeError("processor_start_failed")
        return None

    monkeypatch.setattr(processor, "process", invalid_process)
    with pytest.raises(ImportProcessingWorkerError, match="import_processor_task_start_failed"):
        _run_parent(
            catalog=catalog,
            claim_window_authority=_ClaimWindowAuthority(),
            processor=processor,
        )

    assert catalog.fail_calls[0]["claim"].processing_revision == 1
    assert catalog.fail_calls[0]["failure_codes"] == ("import_processing_worker_failed",)


@pytest.mark.parametrize("failed_call", (1, 2), ids=("processor", "heartbeat"))
@pytest.mark.parametrize("failure_type", (RuntimeError, asyncio.CancelledError), ids=("failure", "cancel"))
def test_task_start_failure_closes_unsubmitted_coroutine_and_records_terminal_state(
    monkeypatch: pytest.MonkeyPatch,
    failed_call: int,
    failure_type: type[RuntimeError] | type[asyncio.CancelledError],
) -> None:
    """任一协作任务创建失败都关闭未交付协程，回收已创建成员，并按原原因保存终态。"""

    catalog = _ImportCatalog()
    processor = _CancelableProcessor()
    real_create_task = asyncio.create_task
    created_tasks: list[asyncio.Task[None]] = []
    unsubmitted: list[CoroutineType[Any, Any, None]] = []
    failure = failure_type("task_start_failed")
    call_count = 0

    def fail_selected_create_task(
        coroutine: Coroutine[Any, Any, None],
        *,
        name: str,
    ) -> asyncio.Task[None]:
        nonlocal call_count
        call_count += 1
        if call_count == failed_call:
            assert isinstance(coroutine, CoroutineType)
            unsubmitted.append(coroutine)
            raise failure
        task = real_create_task(coroutine, name=name)
        created_tasks.append(task)
        return task

    monkeypatch.setattr(asyncio, "create_task", fail_selected_create_task)
    canceled = isinstance(failure, asyncio.CancelledError)
    try:
        with pytest.raises(asyncio.CancelledError if canceled else ImportProcessingWorkerError) as caught:
            _run_parent(
                catalog=catalog,
                claim_window_authority=_ClaimWindowAuthority(),
                processor=processor,
            )
        assert (caught.value if canceled else caught.value.__cause__) is failure
        assert len(created_tasks) == failed_call - 1
        assert all(task.cancelled() for task in created_tasks)
        assert len(unsubmitted) == 1 and unsubmitted[0].cr_frame is None
        assert catalog.fail_calls[0]["terminal_state"] is (
            ImportTerminalStateV1.CANCELED if canceled else ImportTerminalStateV1.FAILED_RETRYABLE
        )
        assert catalog.fail_calls[0]["failure_codes"] == (
            "import_processing_canceled" if canceled else "import_processing_worker_failed",
        )
    finally:
        for coroutine in unsubmitted:
            coroutine.close()


def test_lost_claim_window_cancels_processor_and_does_not_report_database_failure_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """占用已被其他修订替换时停止处理，且不得伪报失败状态已保存。"""

    monkeypatch.setattr(runner_module, "_IMPORT_HEARTBEAT_INTERVAL_SECONDS", 0.01)
    catalog = _HeartbeatCatalog("lost")
    processor = _CancelableProcessor()

    with pytest.raises(ImportOperationIntegrityError, match="当前占用未能写入"):
        _run_parent(
            catalog=catalog,
            claim_window_authority=_RenewingClaimWindowAuthority(),
            processor=processor,
        )

    assert processor.canceled
    assert len(catalog.heartbeat_calls) == 1
    assert catalog.fail_calls[0]["claim"].processing_revision == 1


def test_database_write_error_is_not_reported_as_lost_claim_window() -> None:
    """普通数据库故障保留原因链，不能伪装成占用已被其他修订替换。"""

    catalog = _HeartbeatCatalog("write_error")
    with pytest.raises(
        ImportProcessingFailureWriteError,
        match="import_processing_failure_write_failed",
    ) as captured:
        _run_parent(
            catalog=catalog,
            claim_window_authority=_ClaimWindowAuthority(),
            processor=_FailingProcessor(),
        )

    assert isinstance(captured.value.__cause__, RuntimeError)
    assert str(captured.value.__cause__) == "database_unavailable"


def test_low_capacity_import_commit_preserves_failure_and_heartbeat_writes() -> None:
    """处理期间跌入紧急档只阻断普通提交，失败收口仍使用最新续期后的修订号。"""

    capacity = MutableStorageCapacityV1()
    catalog = _HeartbeatCatalog()
    authority = _RenewingClaimWindowAuthority()

    class CommitAfterCapacityDrop:
        """模拟解析已完成、正式目录提交前容量下降。"""

        async def process(self, *, package: ImportPackageHandlePort, session: ImportProcessingSessionPort) -> None:
            capacity.snapshot = StorageCapacitySnapshotV1(None, None)
            await session.commit(
                manifest_digest_input_canonical_bytes=b"{}",
                acl_policy_validation_bytes=(),
                object_results=(),
            )

    with pytest.raises(ImportProcessingWorkerError) as captured:
        _run_parent(
            catalog=catalog,
            claim_window_authority=authority,
            processor=CommitAfterCapacityDrop(),
            storage_capacity=capacity,
        )
    assert isinstance(captured.value.__cause__, StorageCapacityUnavailable)
    assert len(catalog.heartbeat_calls) == 1
    assert len(catalog.fail_calls) == 1
    assert catalog.fail_calls[0]["claim"].processing_revision == 2


@pytest.mark.parametrize("phase", ["start", "commit"])
def test_original_actor_is_rechecked_before_processing_and_catalog_adoption(phase: str) -> None:
    """停用账号不能启动解析或采用结果；父任务仍可持久化失败并退出。"""
    catalog = _HeartbeatCatalog()

    class RevokedAuthority:
        async def verify(self, operation_ref: str) -> None:
            assert operation_ref == _OPERATION_REF
            raise OperationAuthorityRevoked()

    class ProcessingBoundary:
        async def process(self, *, package: ImportPackageHandlePort, session: ImportProcessingSessionPort) -> None:
            if phase == "start":
                await session.advance(ImportProcessingStageV1.MALWARE_SCAN)
            else:
                await session.commit(
                    manifest_digest_input_canonical_bytes=b"{}",
                    acl_policy_validation_bytes=(), object_results=(),
                )
            pytest.fail("失权主体不应越过正式阶段或目录写入")

    with pytest.raises(ImportProcessingWorkerError) as captured:
        _run_parent(
            catalog=catalog, claim_window_authority=_RenewingClaimWindowAuthority(),
            processor=ProcessingBoundary(), operation_authority=RevokedAuthority(),
        )
    assert isinstance(captured.value.__cause__, OperationAuthorityRevoked)
    assert len(catalog.fail_calls) == 1


def test_low_capacity_rejects_import_claim_resources_before_claim_window() -> None:
    """尚未创建领取资源时已低于普通写阈值，连新占用都不签发。"""

    capacity = MutableStorageCapacityV1(StorageCapacitySnapshotV1(59 * 1_073_741_824, 3_000_000))
    catalog = _ImportCatalog()
    authority = _ClaimWindowAuthority()
    with pytest.raises(StorageCapacityUnavailable):
        _run_parent(
            catalog=catalog,
            claim_window_authority=authority,
            processor=_ClaimProcessor(),
            storage_capacity=capacity,
        )
    assert authority.calls == []
    assert catalog.claim_calls == []
    assert catalog.fail_calls == []


def test_parent_runner_rejects_missing_pipeline_bindings_before_inbox_or_database_claim() -> None:
    """ClamAV、Docling、CAS、TEI、Qdrant 未绑定时不留下 running 包。"""

    handle = _PackageHandle()
    inbox = _Inbox(handle)
    catalog = _ImportCatalog()
    with pytest.raises(
        ImportProcessingCapabilityUnavailable,
        match="import_processing_bindings_unavailable",
    ):
        asyncio.run(
            KnowledgeImportPackageParentRunner(
                storage_capacity=MutableStorageCapacityV1(),
                inbox=inbox,
                catalog=catalog,
                claim_window_authority=None,
                processor_factory=None,
                operation_authority=_OperationAuthority(),
            ).run_import_package(
                ImportPackageProcessingRequestV1(_OPERATION_REF),
                space_ref=_SPACE_REF,
                manifest_digest=_MANIFEST_DIGEST,
            )
        )

    assert inbox.calls == []
    assert catalog.claim_calls == []
    assert handle.verify_calls == 0


def test_default_composition_exposes_parent_route_without_forging_pipeline_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """默认组合可构造资料导入服务，真实处理能力仍由父执行器检查。"""

    from knowledge_base import composition
    from knowledge_base.domain.execution.service_endpoints import (
        KnowledgeServiceEndpointProfileV1,
        KnowledgeServiceEndpointsV1,
    )

    endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION)
    monkeypatch.setattr(composition, "_load_control_service_endpoints_v1", lambda: endpoints)
    application = build_kbctl_application_factory_v1().build_import_package_processing()

    assert isinstance(application, ImportPackageProcessingService)
