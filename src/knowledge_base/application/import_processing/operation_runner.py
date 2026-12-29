"""按已提交操作引用领取并处理一个固定导入包。"""

from __future__ import annotations

import asyncio
import hmac
from collections.abc import Coroutine, Mapping, Sequence
from typing import Any, Final

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.domain.build.build_broker import (
    ImportBuildOperationKindV1,
    ImportBuildWorkerInputV1,
    ImportPackageIdentityContextBindingV1,
)
from knowledge_base.domain.build.cas_publication import CasPublicationObjectV1
from knowledge_base.domain.governance.control import (
    ImportPackageProcessingRequestV1,
    OperationCommandTypeV1,
    OperationStateV1,
    OperationStatusV1,
    require_caller_uid_v1,
)
from knowledge_base.domain.import_processing.diagnostics import ImportDiagnosticV1
from knowledge_base.ports.build_broker import ImportBuildDispatchPort
from knowledge_base.ports.control import (
    ImportBuildOperationStatusReaderPort,
    ImportPackageProcessorPort,
)
from knowledge_base.ports.imports import (
    ImportCatalogPort,
    ImportClaimProcessorFactoryPort,
    ImportClaimProcessorPort,
    ImportClaimWindowAuthorityPort,
    ImportCleanupRequiresAttention,
    ImportInboxPort,
    ImportPackageHandlePort,
    ImportProcessingClaimLostError,
    ImportProcessingClaimV1,
    ImportProcessingClaimWindowV1,
    ImportProcessingSessionPort,
    ImportProcessingStageV1,
    ImportTerminalStateV1,
)
from knowledge_base.ports.operation_authority import OperationAuthorityGuardPortV1
from knowledge_base.ports.storage_capacity import StorageCapacityObservationPort

_IMPORT_HEARTBEAT_INTERVAL_SECONDS: Final = 30.0
_PUBLICATION_RECHECK_SECONDS: Final = 5.0
_CANCELED_FAILURE_CODE: Final = ("import_processing_canceled",)
_HEARTBEAT_FAILURE_CODE: Final = ("import_processing_heartbeat_failed",)
_INCOMPLETE_FAILURE_CODE: Final = ("import_processing_incomplete",)
_WORKER_FAILURE_CODE: Final = ("import_processing_worker_failed",)


class ImportOperationIntegrityError(RuntimeError):
    """数据库重新读取的身份或父任务结束状态与本次资料导入不一致。"""


class ImportProcessingCapabilityUnavailable(RuntimeError):
    """资料处理所需的数据库时间占用或独立处理环境尚未完成绑定。"""


class ImportProcessingHeartbeatError(RuntimeError):
    """资料包处理期间的数据库续期任务异常结束。"""


class ImportProcessingWorkerError(RuntimeError):
    """资料包处理器异常结束或未写入最终状态。"""


class ImportProcessingFailureWriteError(RuntimeError):
    """当前数据库调用未能保存资料包失败状态。"""


class _ImportProcessingSession(ImportProcessingSessionPort):
    """串行保存最新数据库修订号，供处理器与续期任务共同使用。"""

    def __init__(
        self,
        *,
        catalog: ImportCatalogPort,
        claim_window_authority: ImportClaimWindowAuthorityPort,
        claim: ImportProcessingClaimV1,
        storage_capacity: StorageCapacityObservationPort,
        operation_authority: OperationAuthorityGuardPortV1,
    ) -> None:
        self._catalog = catalog
        self._storage_capacity = storage_capacity
        self._operation_authority = operation_authority
        self._claim_window_authority = claim_window_authority
        self._claim = claim
        self._lock = asyncio.Lock()
        self._terminal = False

    @property
    def current_claim(self) -> ImportProcessingClaimV1:
        """返回最近一次数据库成功写入对应的不可变处理身份。"""

        return self._claim

    @property
    def terminal(self) -> bool:
        """说明当前处理是否已经成功写入数据库最终状态。"""

        return self._terminal

    async def heartbeat(self) -> bool:
        """续期当前数据库占用；最终状态已写入时不再访问数据库。"""

        async with self._lock:
            if self._terminal:
                return False
            previous = self._claim
            claim_window = await self._claim_window_authority.renew(claim=previous)
            self._require_renewed_claim_window(claim_window, previous=previous, require_extension=True)
            renewed = await self._catalog.heartbeat(
                claim=previous,
                claim_expires_at=claim_window.claim_expires_at,
            )
            self._claim = self._require_updated_claim(
                renewed,
                previous=previous,
                expected_stage=previous.processing_stage,
                claim_window=claim_window,
            )
            return True

    async def advance(
        self,
        next_stage: ImportProcessingStageV1,
    ) -> ImportProcessingClaimV1:
        """用最新修订号和新数据库截止时间进入下一阶段。"""

        if not isinstance(next_stage, ImportProcessingStageV1):
            raise ImportOperationIntegrityError("资料包下一处理阶段类型无效")
        async with self._lock:
            self._require_active()
            previous = self._claim
            if previous.processing_stage == ImportProcessingStageV1.IDENTITY_CHECK.value:
                await self._operation_authority.verify(previous.processing_operation_ref)
            claim_window = await self._claim_window_authority.renew(claim=previous)
            self._require_renewed_claim_window(claim_window, previous=previous, require_extension=False)
            self._storage_capacity.observe_capacity().require_persistent_write()
            advanced = await self._catalog.advance(
                claim=previous,
                next_stage=next_stage,
                claim_expires_at=claim_window.claim_expires_at,
            )
            self._claim = self._require_updated_claim(
                advanced,
                previous=previous,
                expected_stage=next_stage.value,
                claim_window=claim_window,
            )
            return self._claim

    async def fail(
        self,
        terminal_state: ImportTerminalStateV1,
        failure_codes: Sequence[str],
        *, diagnostics: Sequence[ImportDiagnosticV1] = (),
    ) -> None:
        """用最新修订号写入固定失败状态，并停止后续续期。"""

        async with self._lock:
            self._require_active()
            await self._catalog.fail(
                claim=self._claim,
                terminal_state=terminal_state,
                failure_codes=failure_codes,
                diagnostics=diagnostics,
            )
            self._terminal = True

    async def register_publication(self, *, objects: Sequence[CasPublicationObjectV1]) -> None:
        """保留解析结果，等待清理时释放会话锁供续租，仅凭完整登记回执授权物理发布。"""
        while True:
            async with self._lock:
                self._require_active()
                self._storage_capacity.observe_capacity().require_persistent_write()
                wait = await self._catalog.register_publication(claim=self._claim, objects=objects)
            if wait is None:
                return
            if wait == "cleanup_requires_attention":
                raise ImportCleanupRequiresAttention
            if wait != "waiting_cleanup":
                raise ImportOperationIntegrityError("未知的内容登记回执")
            await asyncio.sleep(_PUBLICATION_RECHECK_SECONDS)

    async def commit(
        self,
        *,
        manifest_digest_input_canonical_bytes: bytes,
        acl_policy_validation_bytes: Sequence[Mapping[str, object]],
        object_results: Sequence[Mapping[str, object]],
    ) -> Mapping[str, object]:
        """提交前先续期，再用最新修订号写入全部已验证结果。"""

        async with self._lock:
            self._require_active()
            previous = self._claim
            claim_window = await self._claim_window_authority.renew(claim=previous)
            self._require_renewed_claim_window(claim_window, previous=previous, require_extension=False)
            renewed = await self._catalog.heartbeat(
                claim=previous,
                claim_expires_at=claim_window.claim_expires_at,
            )
            self._claim = self._require_updated_claim(
                renewed,
                previous=previous,
                expected_stage=previous.processing_stage,
                claim_window=claim_window,
            )
            self._storage_capacity.observe_capacity().require_persistent_write()
            await self._operation_authority.verify(self._claim.processing_operation_ref)
            result = await self._catalog.commit(
                claim=self._claim,
                manifest_digest_input_canonical_bytes=(manifest_digest_input_canonical_bytes),
                acl_policy_validation_bytes=acl_policy_validation_bytes,
                object_results=object_results,
            )
            self._terminal = True
            return result

    def _require_active(self) -> None:
        """最终状态写入后拒绝再次改变同一资料包。"""

        if self._terminal:
            raise ImportOperationIntegrityError("资料包处理已写入数据库最终状态")

    @staticmethod
    def _require_renewed_claim_window(
        claim_window: ImportProcessingClaimWindowV1,
        *,
        previous: ImportProcessingClaimV1,
        require_extension: bool,
    ) -> None:
        """要求数据库保持占用引用，并按调用用途延长截止时间。"""

        if not isinstance(claim_window, ImportProcessingClaimWindowV1):
            raise ImportOperationIntegrityError("ImportClaimWindowAuthorityPort 没有返回 ImportProcessingClaimWindowV1")
        deadline_moved_back = claim_window.claim_expires_at < previous.processing_claim_expires_at
        heartbeat_not_extended = (
            require_extension and claim_window.claim_expires_at <= previous.processing_claim_expires_at
        )
        if claim_window.claim_ref != previous.processing_claim_ref or deadline_moved_back or heartbeat_not_extended:
            raise ImportOperationIntegrityError("数据库没有延长当前资料包独占处理截止时间")

    @staticmethod
    def _require_updated_claim(
        updated: ImportProcessingClaimV1,
        *,
        previous: ImportProcessingClaimV1,
        expected_stage: str,
        claim_window: ImportProcessingClaimWindowV1,
    ) -> ImportProcessingClaimV1:
        """要求数据库只增加一次修订号且保持本次处理身份。"""

        if not isinstance(updated, ImportProcessingClaimV1):
            raise ImportOperationIntegrityError("资料包处理更新没有返回固定 DTO")
        if not (
            updated.space_ref == previous.space_ref
            and updated.import_package_ref == previous.import_package_ref
            and updated.processing_operation_ref == previous.processing_operation_ref
            and updated.processing_claim_ref == previous.processing_claim_ref
            and updated.processing_revision == previous.processing_revision + 1
            and updated.processing_stage == expected_stage
            and updated.processing_claim_expires_at == claim_window.claim_expires_at
        ):
            raise ImportOperationIntegrityError("数据库返回了不一致的资料包处理修订")
        return updated


class KnowledgeImportPackageParentRunner:
    """以固定导入箱和数据库返回的处理身份、清单摘要、占用引用及修订号运行唯一资料处理父任务。"""

    def __init__(
        self,
        *,
        inbox: ImportInboxPort,
        catalog: ImportCatalogPort,
        claim_window_authority: ImportClaimWindowAuthorityPort | None,
        processor_factory: ImportClaimProcessorFactoryPort | None,
        storage_capacity: StorageCapacityObservationPort,
        operation_authority: OperationAuthorityGuardPortV1,
    ) -> None:
        """绑定唯一导入箱、目录端口及可用时的租约和专属处理器工厂。

        参数:
            inbox（ImportInboxPort）表示按空间和清单摘要打开唯一不可变导入包的端口。
            catalog（ImportCatalogPort）表示领取、推进并原子提交资料目录状态的数据库端口。
            claim_window_authority（ImportClaimWindowAuthorityPort | None）表示签发并续持本次独占处理窗口的端口。
            processor_factory（ImportClaimProcessorFactoryPort | None）表示为每次领取创建隔离资源和处理器的工厂。
            storage_capacity（StorageCapacityObservationPort）表示已挂载 CAS 根的即时容量观测，不阻止失败登记。
            operation_authority（OperationAuthorityGuardPortV1）表示开始处理与采用目录前的原主体当前权限核验。
        """

        self._inbox = inbox
        self._catalog = catalog
        self._claim_window_authority = claim_window_authority
        self._processor_factory = processor_factory
        self._storage_capacity = storage_capacity
        self._operation_authority = operation_authority

    async def run_import_package(
        self,
        operation: ImportPackageProcessingRequestV1,
        *,
        space_ref: str,
        manifest_digest: str,
    ) -> None:
        """领取唯一清单，并在本次占用专属环境中执行完整处理。

        参数:
            operation（ImportPackageProcessingRequestV1）表示数据库已受理的资料导入操作引用。
            space_ref（str）表示该操作唯一绑定的知识空间 UUIDv7。
            manifest_digest（str）表示待打开导入包清单的带前缀 SHA-256。

        副作用:
            领取数据库目录行、续持独占窗口，并由处理器提交唯一成功或失败终态。
        """

        if not isinstance(operation, ImportPackageProcessingRequestV1):
            raise KnowledgeContractError("资料导入父任务必须使用冻结操作 DTO")
        claim_window_authority = self._claim_window_authority
        processor_factory = self._processor_factory
        if claim_window_authority is None or processor_factory is None:
            # 不能先领取再发现数据库占用、内容扫描、文档解析或内容存储尚不可用，
            # 否则会留下没有真实处理者的 running 行和可复用的旧任务目录。
            raise ImportProcessingCapabilityUnavailable("import_processing_bindings_unavailable")

        with self._inbox.open_unique_package(
            space_ref=space_ref,
            manifest_digest=manifest_digest,
        ) as package_handle:
            package = package_handle.package
            if package.space_ref != space_ref or not hmac.compare_digest(
                package.manifest_digest,
                manifest_digest,
            ):
                raise ImportOperationIntegrityError("固定导入箱返回了其他空间或清单")
            package_handle.verify_tree_unchanged()
            self._storage_capacity.observe_capacity().require_persistent_write()
            claim_window = await claim_window_authority.issue(
                operation_ref=operation.operation_ref,
                package_ref=package.package_ref,
            )
            self._require_claim_window(claim_window)
            async with processor_factory.open_unique_claim(
                operation_ref=operation.operation_ref,
                package_ref=package.package_ref,
                claim_ref=claim_window.claim_ref,
            ) as processor:
                claim = await self._catalog.claim(
                    package=package,
                    operation_ref=operation.operation_ref,
                    claim_ref=claim_window.claim_ref,
                    claim_expires_at=claim_window.claim_expires_at,
                )
                if claim is None:
                    # 领取事务可以因同内容清理或并发领取返回空。原操作状态由控制面回读。
                    return
                if not (
                    claim.space_ref == space_ref
                    and claim.import_package_ref == package.package_ref
                    and claim.processing_operation_ref == operation.operation_ref
                    and claim.processing_claim_ref == claim_window.claim_ref
                    and claim.processing_claim_expires_at == claim_window.claim_expires_at
                ):
                    raise ImportOperationIntegrityError("数据库领取结果与本次导入包处理引用不一致")
                session = _ImportProcessingSession(
                    catalog=self._catalog,
                    claim_window_authority=claim_window_authority,
                    claim=claim,
                    storage_capacity=self._storage_capacity,
                    operation_authority=self._operation_authority,
                )
                await self._run_processor_with_heartbeat(
                    processor=processor,
                    package_handle=package_handle,
                    session=session,
                )
            package_handle.verify_tree_unchanged()

    @staticmethod
    async def _run_processor_with_heartbeat(
        *,
        processor: ImportClaimProcessorPort,
        package_handle: ImportPackageHandlePort,
        session: _ImportProcessingSession,
    ) -> None:
        """同时运行处理器和固定续期任务，任一异常都停止另一方。"""

        processor_task: asyncio.Task[None] | None = None
        heartbeat_task: asyncio.Task[None] | None = None
        try:
            try:
                processor_coroutine = processor.process(
                    package=package_handle,
                    session=session,
                )
                processor_task = _create_task(
                    processor_coroutine,
                    name="knowledge-import-processor",
                )
                heartbeat_task = _create_task(
                    KnowledgeImportPackageParentRunner._heartbeat_loop(session),
                    name="knowledge-import-heartbeat",
                )
            except Exception as startup_error:
                await _cancel_task(processor_task)
                await _mark_failed(session, failure_codes=_WORKER_FAILURE_CODE)
                raise ImportProcessingWorkerError("import_processor_task_start_failed") from startup_error

            done, _pending = await asyncio.wait(
                {processor_task, heartbeat_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if heartbeat_task in done:
                if heartbeat_task.cancelled():
                    await _cancel_task(processor_task)
                    await _mark_failed(
                        session,
                        failure_codes=_HEARTBEAT_FAILURE_CODE,
                    )
                    raise ImportProcessingHeartbeatError("import_heartbeat_task_canceled")
                heartbeat_error = heartbeat_task.exception()
                if heartbeat_error is not None:
                    await _cancel_task(processor_task)
                    await _mark_failed(
                        session,
                        failure_codes=_HEARTBEAT_FAILURE_CODE,
                    )
                    raise ImportProcessingHeartbeatError("import_heartbeat_task_failed") from (heartbeat_error)
                if processor_task not in done:
                    await processor_task

            if processor_task.cancelled():
                await _cancel_task(heartbeat_task)
                await _mark_failed(session, failure_codes=_WORKER_FAILURE_CODE)
                raise ImportProcessingWorkerError("import_processor_task_canceled")
            processor_error = processor_task.exception()
            if processor_error is not None:
                await _cancel_task(heartbeat_task)
                await _mark_failed(session, failure_codes=_WORKER_FAILURE_CODE)
                raise ImportProcessingWorkerError("import_processor_task_failed") from processor_error
            await _cancel_task(heartbeat_task)
            if not session.terminal:
                await _mark_failed(session, failure_codes=_INCOMPLETE_FAILURE_CODE)
                raise ImportProcessingWorkerError("import_processor_terminal_state_missing")
        except asyncio.CancelledError as canceled:
            await _cancel_task(processor_task)
            await _cancel_task(heartbeat_task)
            if not session.terminal:
                try:
                    await session.fail(
                        ImportTerminalStateV1.CANCELED,
                        _CANCELED_FAILURE_CODE,
                    )
                except Exception:
                    canceled.add_note("资料包取消状态未能由当前占用写入")
            raise
        finally:
            await _cancel_task(processor_task)
            await _cancel_task(heartbeat_task)

    @staticmethod
    async def _heartbeat_loop(session: _ImportProcessingSession) -> None:
        """每三十秒续期一次，直到处理器写入数据库最终状态。"""

        while True:
            await asyncio.sleep(_IMPORT_HEARTBEAT_INTERVAL_SECONDS)
            if not await session.heartbeat():
                return

    @staticmethod
    def _require_claim_window(claim_window: ImportProcessingClaimWindowV1) -> None:
        """只接受数据库生成的固定独占处理引用和 UTC 截止时间。"""

        if not isinstance(claim_window, ImportProcessingClaimWindowV1):
            raise ImportOperationIntegrityError("ImportClaimWindowAuthorityPort 没有返回 ImportProcessingClaimWindowV1")


async def _mark_failed(
    session: _ImportProcessingSession,
    *,
    failure_codes: Sequence[str],
) -> None:
    """若当前占用仍有效，则把异常处理写为可重试失败。"""

    if session.terminal:
        return
    try:
        await session.fail(
            ImportTerminalStateV1.FAILED_RETRYABLE,
            failure_codes,
        )
    except ImportProcessingClaimLostError as error:
        raise ImportOperationIntegrityError("当前占用未能写入资料包失败状态") from error
    except Exception as error:
        raise ImportProcessingFailureWriteError("import_processing_failure_write_failed") from error


async def _cancel_task(task: asyncio.Task[object] | None) -> None:
    """取消一个协作任务并取走其异常，避免任务在父调用后继续运行。"""

    if task is None:
        return
    if not task.done():
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)


def _create_task(
    coroutine: Coroutine[Any, Any, None],
    *,
    name: str,
) -> asyncio.Task[None]:
    """创建归父任务回收的子任务；创建失败则关闭未交付协程并保留原异常。"""

    try:
        return asyncio.create_task(coroutine, name=name)
    except BaseException:
        if asyncio.iscoroutine(coroutine):
            coroutine.close()
        raise


class ImportPackageProcessingService:
    """控制容器只解析资料包数据库绑定，并交给共用宿主 broker。"""

    def __init__(
        self,
        repository: ImportBuildOperationStatusReaderPort,
        dispatcher: ImportBuildDispatchPort,
    ) -> None:
        """绑定控制角色状态读取端口和当前调用专属的宿主调度端口。

        参数:
            repository（ImportBuildOperationStatusReaderPort）表示读取资料导入操作权威绑定的数据库端口。
            dispatcher（ImportBuildDispatchPort）表示只接受密封资料导入绑定的一次性 broker 端口。
        """

        if not callable(getattr(repository, "read_operation_status", None)):
            raise TypeError("import_operation_status_reader_invalid")
        if not callable(getattr(dispatcher, "launch", None)):
            raise TypeError("import_build_dispatcher_invalid")
        self._repository = repository
        self._dispatcher = dispatcher

    async def run(
        self,
        operation: ImportPackageProcessingRequestV1,
        *,
        caller_uid: int,
    ) -> OperationStatusV1:
        """只允许 direct-root 派发，并在 broker ACK 后重新核对同一数据库身份。

        参数:
            operation（ImportPackageProcessingRequestV1）表示待处理资料导入的唯一数据库操作引用。
            caller_uid（int）表示必须为零的 direct-root 可信调用者 UID。

        返回:
            OperationStatusV1: broker 确认派发后重新读取的原绑定状态；accepted 仍表示等待父工作器领取。
        """

        if not isinstance(operation, ImportPackageProcessingRequestV1):
            raise KnowledgeContractError("资料导入内部操作必须使用冻结 DTO")
        if require_caller_uid_v1(caller_uid) != 0:
            raise KnowledgeContractError("process-import-package 只允许 direct-root")

        before = await self._repository.read_operation_status(operation.operation_ref)
        binding = resolve_import_package_binding(
            operation,
            before,
            required_state=OperationStateV1.ACCEPTED,
        )
        await self._dispatcher.launch(binding)

        after = await self._repository.read_operation_status(operation.operation_ref)
        after_binding = resolve_import_package_binding(operation, after)
        if after_binding != binding:
            raise ImportOperationIntegrityError("导入包处理后操作引用或清单摘要发生变化")
        if after.state not in {
            # ACK 只证明宿主已派发；父工作器的数据库领取可以晚于这次只读回查。
            # 原样返回 accepted，不能伪造 running 或通过重复派发来等待状态变化。
            OperationStateV1.ACCEPTED,
            OperationStateV1.RUNNING,
            OperationStateV1.SUCCEEDED,
            OperationStateV1.FAILED_RETRYABLE,
            OperationStateV1.FAILED_TERMINAL,
        }:
            raise ImportOperationIntegrityError("资料导入派发后数据库状态不在允许的受理、运行或结束集合")
        return after


class ImportPackageWorkerServiceV1:
    """资料导入父工作器依靠领取与最终提交函数重证并处理唯一资料包。"""

    def __init__(
        self,
        *,
        runner: ImportPackageProcessorPort,
    ) -> None:
        """绑定真正执行领取、阶段推进和目录提交的资料导入父运行器。

        参数:
            runner（ImportPackageProcessorPort）表示处理一个数据库密封导入包的父任务端口。
        """

        if not callable(getattr(runner, "run_import_package", None)):
            raise TypeError("import_package_runner_invalid")
        self._runner = runner

    async def run(self, task_input: ImportBuildWorkerInputV1) -> ImportPackageIdentityContextBindingV1:
        """以密封任务调用领取、阶段推进和最终提交，并返回同一任务绑定。

        参数:
            task_input（ImportBuildWorkerInputV1）表示宿主 broker 密封并交给本父工作器的资料导入输入。

        返回:
            ImportPackageIdentityContextBindingV1: 处理完成后原样返回且已在调用前核验的数据库权限绑定。
        """

        if (
            not isinstance(task_input, ImportBuildWorkerInputV1)
            or task_input.operation_kind is not ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING
            or not isinstance(task_input.authority_binding, ImportPackageIdentityContextBindingV1)
        ):
            raise KnowledgeContractError("资料导入父工作器必须使用固定任务输入")
        expected = task_input.authority_binding
        operation = ImportPackageProcessingRequestV1(operation_ref=expected.operation_ref)
        await self._runner.run_import_package(
            operation,
            space_ref=expected.space_ref,
            manifest_digest=expected.manifest_digest,
        )
        return expected


def resolve_import_package_binding(
    operation: ImportPackageProcessingRequestV1,
    status: OperationStatusV1,
    *,
    required_state: OperationStateV1 | None = None,
) -> ImportPackageIdentityContextBindingV1:
    """逐项核对操作、命令、空间和清单摘要，形成唯一 sealed plan 绑定。"""

    if not isinstance(status, OperationStatusV1):
        raise ImportOperationIntegrityError("状态读取端口没有返回固定操作状态")
    if status.operation_ref != operation.operation_ref:
        raise ImportOperationIntegrityError("状态读取端口返回了其他 operation_ref")
    if status.command_type is not OperationCommandTypeV1.IMPORT_PACKAGE_ACCEPT:
        raise ImportOperationIntegrityError("process-import-package 操作不是资料包接收命令")
    if required_state is not None and status.state is not required_state:
        raise ImportOperationIntegrityError("资料包接收操作不在可启动状态")
    if status.space_ref is None:
        raise ImportOperationIntegrityError("资料包接收操作缺少知识库空间引用")
    detail = status.status_detail.to_json_object()
    # 允许字段和摘要格式已由 OperationStatusDetailV1 按命令校验；任务进度不属于资料包身份。
    # 任务进度不参与资料包身份；启动只需校验已受理操作的清单摘要。
    manifest_digest = detail.get("import_manifest_digest")
    if not isinstance(manifest_digest, str):
        raise ImportOperationIntegrityError("资料包接收操作缺少唯一清单摘要")
    previous_ref = detail.get("retry_previous_operation_ref")
    if previous_ref is not None and not isinstance(previous_ref, str):
        raise ImportOperationIntegrityError("资料包原失败操作引用格式无效")
    return ImportPackageIdentityContextBindingV1(
        operation_ref=operation.operation_ref,
        space_ref=status.space_ref,
        manifest_digest=manifest_digest,
        retry_previous_operation_ref=previous_ref,
    )
