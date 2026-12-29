"""把已领取导入包按五个数据库阶段处理到一次原子目录提交。"""

from __future__ import annotations

import asyncio
import hmac
import uuid
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    ExitStack,
    asynccontextmanager,
    suppress,
)
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from threading import Event
from typing import Final, Protocol

from agent_contracts.knowledge.primitives import KnowledgeContractError, decode_canonical_json_object_v1
from agent_contracts.observability.failure_location import write_failure_location_v1
from agent_contracts.observability.phases import observe_runtime_phase_v1
from knowledge_base.application.import_processing.content_safety import (
    CanonicalContentSafetyAnalyzerV1,
    CanonicalContentSafetyCandidateV1,
    CanonicalSafetySegmentV1,
    ContentSafetyRejected,
)
from knowledge_base.application.import_processing.format_classifier import (
    FileFormatDetectionResultV1,
    FileFormatDetectionStateV1,
)
from knowledge_base.application.import_processing.source_document_processing import (
    ClassifiedDocumentParseCandidateV1,
    SourceDocumentProcessingRejected,
    SourceDocumentProcessingUnverifiable,
    SourceDocumentRawScanClassifyParseV1,
)
from knowledge_base.domain.build.build_input import CANONICAL_MATERIAL_MAXIMUM_BYTES_V1
from knowledge_base.domain.build.cas_publication import CasPublicationObjectV1, normalize_cas_publication_objects_v1
from knowledge_base.domain.foundation.canonical import CanonicalSelfDigestObjectV1, is_sha256_v1
from knowledge_base.domain.import_processing.document_parser import (
    TEXT_AND_MEDIA_COVERAGE_V2,
    validate_text_parse_completeness_v1,
)
from knowledge_base.domain.import_processing.imports import (
    ImmutableImportPackageV1,
    ImportObjectV1,
)
from knowledge_base.ports.content import ContentAddressedStorePort
from knowledge_base.ports.document_processing import (
    DocumentContentRejected,
    DocumentParseCandidatePort,
    MalwareScannerPort,
    MalwareScanResultV1,
    MalwareScanStageV1,
)
from knowledge_base.ports.imports import (
    CanonicalParseResultV1,
    ImportCatalogRejected,
    ImportClaimProcessorFactoryPort,
    ImportClaimProcessorPort,
    ImportCleanupRequiresAttention,
    ImportPackageHandlePort,
    ImportProcessingClaimLostError,
    ImportProcessingSessionPort,
    ImportProcessingStageV1,
    ImportTerminalStateV1,
    ParsedMaterialV1,
    StableObjectReaderPort,
    StableStoredContentPort,
)
from knowledge_base.ports.operation_authority import OperationAuthorityRevoked, OperationAuthorityUnavailable

__all__ = [
    "CanonicalMalwareScannerFactoryPort",
    "CanonicalParseResultValidationPort",
    "CanonicalParseValidationSessionPort",
    "ContentAddressedStoreFactoryPort",
    "ImportClaimProcessingResourcesV1",
    "ImportClaimProcessorIntegrityError",
    "ImportClaimResourceFactoryPort",
    "KnowledgeImportClaimProcessorV1",
    "SourceDocumentProcessorFactoryPort",
    "UniqueImportClaimProcessorFactoryV1",
]

_CANONICAL_CONTENT_MAXIMUM_BYTES: Final[int] = 524_288_000
_CONTENT_REJECTION_CODE: Final[tuple[str, ...]] = ("canonical_content_rejected",)
_INTEGRITY_FAILURE_CODE: Final[tuple[str, ...]] = ("import_result_integrity_failed",)
_RETRYABLE_FAILURE_CODE: Final[tuple[str, ...]] = ("import_processing_dependency_failed",)
_FORMAT_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "classified_at",
        "classifier_identity",
        "container_inventory_digest",
        "declared_media_type",
        "detected_format",
        "detected_media_type",
        "finding_codes",
        "package_ref",
        "probe_inventory_digest",
        "reason",
        "file_format_detection_result_digest",
        "file_format_detection_result_ref",
        "source_byte_digest",
        "source_object_ref",
        "status",
    }
)
_PARSE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "block_counts",
        "completed_at",
        "degradation_codes",
        "input_inventory_digest",
        "locator_reconstruction_count",
        "media_counts",
        "ocr_status",
        "output_inventory_digest",
        "package_ref",
        "page_counts",
        "parser_identity",
        "parser_policy_digest",
        "part_counts",
        "document_parse_result_digest",
        "document_parse_result_ref",
        "resource_usage",
        "schema_version",
        "source_object_ref",
        "status",
        "table_counts",
        "termination_reason",
    }
)
_RESOURCE_FIELDS: Final[frozenset[str]] = frozenset(
    {"cpu_time_ms", "elapsed_ms", "output_bytes", "peak_rss_bytes", "peak_temp_bytes"}
)
_CANONICAL_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "canonical_document_digest",
        "canonical_document_ref",
        "canonical_schema",
        "canonical_text_bytes",
        "canonical_text_digest",
        "locator_map_digest",
        "document_parse_result_digest",
        "content_safety_result_digest",
        "source_byte_digest",
        "source_object_ref",
        "structure_digest",
    }
)
_MATERIAL_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "acl_policy_ref",
        "business_effective_at",
        "business_timezone",
        "canonical_document_ref",
        "classification_ref",
        "content_digest",
        "material_digest",
        "material_kind",
        "material_ref",
        "parent_locator",
        "source_version_ref",
    }
)
_ALIAS_FIELDS: Final[frozenset[str]] = frozenset(
    {"alias_ref", "extraction_rule_ref", "identifier_type", "normalized_value"}
)


class ImportClaimProcessorIntegrityError(RuntimeError):
    """解析结果、稳定内容或阶段身份不能证明属于当前导入包。"""


class SourceDocumentProcessorFactoryPort(Protocol):
    """为每个来源对象创建一组不可复用的扫描、分类和解析依赖。"""

    def open_processor(
        self,
        *,
        item: ImportObjectV1,
    ) -> AbstractContextManager[SourceDocumentRawScanClassifyParseV1]:
        """打开只服务当前对象的一次性来源处理器。

        参数:
            item（ImportObjectV1）表示导入清单中当前待扫描、分类和解析的来源对象。

        返回:
            AbstractContextManager[SourceDocumentRawScanClassifyParseV1]:
                退出时关闭对象句柄和解析子任务的一次性处理上下文。
        """

        ...


class CanonicalMalwareScannerFactoryPort(Protocol):
    """为每个规范正文创建一次 canonical ClamAV 调用。"""

    def open_scanner(
        self,
        *,
        item: ImportObjectV1,
    ) -> AbstractContextManager[MalwareScannerPort]:
        """返回动作已固定为 canonical 扫描的一次性扫描器。

        参数:
            item（ImportObjectV1）表示规范正文所来源的当前导入对象身份。

        返回:
            AbstractContextManager[MalwareScannerPort]: 只允许执行一次规范正文扫描并负责关闭传输的上下文。
        """

        ...


class CanonicalParseValidationSessionPort(Protocol):
    """保存已从 Docling 候选独立解码的流式内容和待最终确认的解析结果。"""

    @property
    def canonical_text(self) -> StableStoredContentPort:
        """返回完整规范正文的可重复稳定读取对象。"""

        ...

    def iter_safety_segments(self) -> Iterable[CanonicalSafetySegmentV1]:
        """按冻结顺序流式提供覆盖完整规范内容的有界安全检查段。

        产出:
            CanonicalSafetySegmentV1: 从首字节到末字节无缺口覆盖规范正文的有序检查段。
        """

        ...

    def finalize(
        self,
        *,
        canonical_scan: MalwareScanResultV1,
        safety: CanonicalContentSafetyCandidateV1,
        completed_at: datetime,
    ) -> CanonicalParseResultV1:
        """绑定真实扫描和安全检查结果，形成父进程仍会复核的提交材料。

        参数:
            canonical_scan（MalwareScanResultV1）表示对完整规范正文执行的 ClamAV 扫描结果。
            safety（CanonicalContentSafetyCandidateV1）表示覆盖完整正文的确定性内容安全结论。
            completed_at（datetime）表示数据库提供的本阶段完成时间锚点。

        返回:
            CanonicalParseResultV1: 绑定原始对象、解析候选、正文扫描及安全结论的提交材料。
        """

        ...


class CanonicalParseResultValidationPort(Protocol):
    """独立验证 Docling 候选精确模式，并把输出固定到本次包工作目录。"""

    def open_validation(
        self,
        *,
        package: ImmutableImportPackageV1,
        item: ImportObjectV1,
        classification: FileFormatDetectionResultV1,
        candidate: DocumentParseCandidatePort,
        classified_at: datetime,
    ) -> AbstractContextManager[CanonicalParseValidationSessionPort]:
        """拒绝未知字段、重复键、摘要错配、部分结果和无法重建的定位。

        参数:
            package（ImmutableImportPackageV1）表示已经通过清单与目录身份核验的不可变导入包。
            item（ImportObjectV1）表示当前解析候选必须绑定的来源对象。
            classification（FileFormatDetectionResultV1）表示父进程独立确认的文件格式结果。
            candidate（DocumentParseCandidatePort）表示解析子任务提供的有界候选文件集合。
            classified_at（datetime）表示数据库记录的格式确认时间锚点。

        返回:
            AbstractContextManager[CanonicalParseValidationSessionPort]: 持有稳定正文和待绑定的
                解析结果对象的验证上下文。
        """

        ...


class ContentAddressedStoreFactoryPort(Protocol):
    """只按清单空间打开其独占内容寻址根。"""

    def open_space(self, *, space_ref: str) -> AbstractContextManager[ContentAddressedStorePort]:
        """返回不能跨空间复用的流式内容存储。

        参数:
            space_ref（str）表示当前导入包所属且已经由数据库绑定的知识空间 UUIDv7。

        返回:
            AbstractContextManager[ContentAddressedStorePort]: 只允许访问该空间 CAS 根并负责关闭句柄的上下文。
        """

        ...


@dataclass(frozen=True, slots=True)
class ImportClaimProcessingResourcesV1:
    """一次领取环境内完成五阶段处理所需的全部真实依赖。"""

    source_processors: SourceDocumentProcessorFactoryPort
    parse_validation: CanonicalParseResultValidationPort
    canonical_scanners: CanonicalMalwareScannerFactoryPort
    safety_analyzer: CanonicalContentSafetyAnalyzerV1
    content_stores: ContentAddressedStoreFactoryPort
    result_ref_factory: Callable[[], str]

    def __post_init__(self) -> None:
        """在数据库领取前拒绝明显缺失或不可调用的依赖。"""

        if not isinstance(self.safety_analyzer, CanonicalContentSafetyAnalyzerV1):
            raise TypeError("规范内容安全检查器未绑定")
        if not callable(self.result_ref_factory):
            raise TypeError("资料处理结果引用生成器必须可调用")
        required = (
            (self.source_processors, "open_processor"),
            (self.parse_validation, "open_validation"),
            (self.canonical_scanners, "open_scanner"),
            (self.content_stores, "open_space"),
        )
        if any(not callable(getattr(value, method, None)) for value, method in required):
            raise TypeError("资料处理资源没有实现完整窄端口")


class ImportClaimResourceFactoryPort(Protocol):
    """创建并清理一个领取专属工作目录、任务身份和短时凭据集合。"""

    def open_unique_resources(
        self,
        *,
        operation_ref: str,
        package_ref: str,
        claim_ref: str,
    ) -> AbstractAsyncContextManager[ImportClaimProcessingResourcesV1]:
        """退出时清除本次工作目录、socket、凭据和未发布临时对象。

        参数:
            operation_ref（str）表示当前数据库导入操作的 UUIDv7 引用。
            package_ref（str）表示当前不可变导入包的 UUIDv7 引用。
            claim_ref（str）表示本次独占处理租约的 UUIDv7 引用。

        返回:
            AbstractAsyncContextManager[ImportClaimProcessingResourcesV1]:
                持有本次处理专属依赖并在退出时清理的异步上下文。
        """

        ...


class UniqueImportClaimProcessorFactoryV1(ImportClaimProcessorFactoryPort):
    """拒绝领取身份复用，并在专属资源上下文中构造唯一具体处理器。"""

    def __init__(self, resources: ImportClaimResourceFactoryPort) -> None:
        """保存负责真实隔离与清理的资源工厂。

        参数:
            resources（ImportClaimResourceFactoryPort）表示按领取身份创建唯一工作区及短时资源的工厂。
        """

        if not callable(getattr(resources, "open_unique_resources", None)):
            raise TypeError("资料处理资源工厂无效")
        self._resources = resources
        self._opened: set[tuple[str, str, str]] = set()
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def open_unique_claim(
        self,
        *,
        operation_ref: str,
        package_ref: str,
        claim_ref: str,
    ) -> AsyncIterator[ImportClaimProcessorPort]:
        """每组操作、包和独占处理引用仅创建一次处理器，异常与取消均先清理资源。

        参数:
            operation_ref（str）表示当前数据库导入操作的 UUIDv7 引用。
            package_ref（str）表示该操作唯一绑定的导入包 UUIDv7 引用。
            claim_ref（str）表示数据库签发且不得复用的独占处理引用。

        产出:
            ImportClaimProcessorPort: 仅产生一个绑定专属资源且退出后不可复用的处理器。
        """

        identity = (
            _require_uuidv7(operation_ref, field_name="operation_ref"),
            _require_uuidv7(package_ref, field_name="package_ref"),
            _require_uuidv7(claim_ref, field_name="claim_ref"),
        )
        if len(set(identity)) != 3:
            raise ImportClaimProcessorIntegrityError("资料处理操作、包和独占处理引用不得复用")
        async with self._lock:
            if identity in self._opened:
                raise ImportClaimProcessorIntegrityError("资料处理领取身份已经使用")
            self._opened.add(identity)
        async with self._resources.open_unique_resources(
            operation_ref=identity[0],
            package_ref=identity[1],
            claim_ref=identity[2],
        ) as resources:
            if not isinstance(resources, ImportClaimProcessingResourcesV1):
                raise ImportClaimProcessorIntegrityError("资料处理资源工厂返回了未知对象")
            processor = KnowledgeImportClaimProcessorV1(resources=resources)
            try:
                yield processor
            finally:
                await processor.close()


class KnowledgeImportClaimProcessorV1(ImportClaimProcessorPort):
    """以单工作线程执行阻塞文件边界，同时让数据库续期协程持续运行。"""

    def __init__(self, *, resources: ImportClaimProcessingResourcesV1) -> None:
        """保存领取专属资源；同一实例只允许处理一个包。

        参数:
            resources（ImportClaimProcessingResourcesV1）表示当前领取独享的处理器、扫描器、CAS 和结果标识来源。
        """

        if not isinstance(resources, ImportClaimProcessingResourcesV1):
            raise TypeError("资料处理资源无效")
        self._resources = resources
        self._started = False
        self._closed = False
        self._state: _BlockingClaimState | None = None
        self._executor: ThreadPoolExecutor | None = None

    async def process(
        self,
        *,
        package: ImportPackageHandlePort,
        session: ImportProcessingSessionPort,
    ) -> None:
        """按身份、恶意内容检查、解析、正文检查、提交五步推进并形成唯一完成或失败状态。

        参数:
            package（ImportPackageHandlePort）表示保持目录树和对象身份稳定的已领取导入包句柄。
            session（ImportProcessingSessionPort）表示推进数据库阶段、续持租约并原子提交结果的会话。

        副作用:
            串行调用文件处理边界并通过 ``session`` 写入唯一终态；取消时不伪造终态。
        """

        if self._started or self._closed:
            raise ImportClaimProcessorIntegrityError("资料处理器实例不得复用")
        self._started = True
        if not callable(getattr(package, "verify_tree_unchanged", None)):
            raise ImportClaimProcessorIntegrityError("导入包句柄无效")
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="kb-import-claim")
        self._state = _BlockingClaimState(package=package, resources=self._resources)
        state = self._state
        try:
            try:
                _require_stage(session, ImportProcessingStageV1.IDENTITY_CHECK)
                await self._run_blocking(self._state.verify_identity)

                await session.advance(ImportProcessingStageV1.MALWARE_SCAN)
                _require_stage(session, ImportProcessingStageV1.MALWARE_SCAN)
                await self._run_blocking(self._state.scan_raw_sources)

                await session.advance(ImportProcessingStageV1.PARSE)
                _require_stage(session, ImportProcessingStageV1.PARSE)
                classified_at = _database_observed_at(session)
                with observe_runtime_phase_v1("parse"):
                    await self._run_blocking(lambda: state.parse_sources(classified_at=classified_at))

                await session.advance(ImportProcessingStageV1.CONTENT_SCAN)
                _require_stage(session, ImportProcessingStageV1.CONTENT_SCAN)
                completed_at = _database_observed_at(session)
                await self._run_blocking(lambda: state.scan_and_validate_canonical_content(completed_at=completed_at))

                await session.advance(ImportProcessingStageV1.CATALOG_COMMIT)
                _require_stage(session, ImportProcessingStageV1.CATALOG_COMMIT)
                objects = await self._run_blocking(self._state.publication_objects)
                await session.register_publication(objects=objects)
                object_results = await self._run_blocking(self._state.persist_content_and_build_commit)
                await session.commit(
                    manifest_digest_input_canonical_bytes=(package.package.manifest_digest_input_canonical_bytes),
                    acl_policy_validation_bytes=package.package.acl_validation_envelopes(),
                    object_results=object_results,
                )
            except SourceDocumentProcessingRejected as error:
                await session.fail(ImportTerminalStateV1.REJECTED, error.failure_codes, diagnostics=error.diagnostics)
            except SourceDocumentProcessingUnverifiable as error:
                write_failure_location_v1(error)
                codes = tuple(sorted({detail.issue.reason_code for detail in error.diagnostics}))
                await session.fail(
                    ImportTerminalStateV1.FAILED_RETRYABLE, codes or _RETRYABLE_FAILURE_CODE,
                    diagnostics=error.diagnostics,
                )
            except DocumentContentRejected as error:
                await session.fail(ImportTerminalStateV1.REJECTED, error.failure_codes)
            except ContentSafetyRejected:
                await session.fail(ImportTerminalStateV1.REJECTED, _CONTENT_REJECTION_CODE)
            except OperationAuthorityRevoked:
                await session.fail(ImportTerminalStateV1.FAILED_TERMINAL, ("operation_actor_unavailable",))
            except OperationAuthorityUnavailable as error:
                write_failure_location_v1(error)
                await session.fail(ImportTerminalStateV1.FAILED_RETRYABLE, ("operation_authority_unavailable",))
            except ImportCatalogRejected as error:
                await session.fail(ImportTerminalStateV1.REJECTED, (str(error),))
            except ImportCleanupRequiresAttention:
                await session.fail(
                    ImportTerminalStateV1.FAILED_RETRYABLE, ("import_content_cleanup_requires_attention",)
                )
            except ImportProcessingClaimLostError:
                raise
            except ImportClaimProcessorIntegrityError as error:
                write_failure_location_v1(error)
                await session.fail(ImportTerminalStateV1.FAILED_TERMINAL, _INTEGRITY_FAILURE_CODE)
            except Exception as error:
                write_failure_location_v1(error)
                await session.fail(ImportTerminalStateV1.FAILED_RETRYABLE, _RETRYABLE_FAILURE_CODE)
        finally:
            await self.close()

    async def close(self) -> None:
        """在原线程关闭工作句柄；清理失败或被取消时仍收回线程池。"""

        if self._closed:
            return
        self._closed = True
        state = self._state
        executor = self._executor
        try:
            if state is not None and executor is not None:
                await self._run_blocking(state.close)
        finally:
            if executor is not None:
                executor.shutdown(wait=True, cancel_futures=True)
            self._state = None
            self._executor = None

    async def _run_blocking[ResultT](self, callback: Callable[[], ResultT]) -> ResultT:
        """取消时停止后续工作，重复取消也必须等原文件边界结束并消费其结果。"""

        executor = self._executor
        if executor is None:
            raise ImportClaimProcessorIntegrityError("资料处理工作线程未启动")
        future = asyncio.get_running_loop().run_in_executor(executor, callback)
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            if self._state is not None:
                self._state.request_stop()
            while not future.done():
                try:
                    await asyncio.shield(future)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            with suppress(Exception):
                future.result()
            raise


class _BlockingClaimState:
    """文件句柄、候选与材料只归领取工作线程；停止信号允许主协程跨线程发出。"""

    def __init__(
        self,
        *,
        package: ImportPackageHandlePort,
        resources: ImportClaimProcessingResourcesV1,
    ) -> None:
        self.package_handle = package
        self.package = package.package
        self.resources = resources
        self.stack = ExitStack()
        self.processors: list[SourceDocumentRawScanClassifyParseV1] = []
        self.raw_scans: list[MalwareScanResultV1] = []
        self.classifications: list[FileFormatDetectionResultV1] = []
        self.validations: list[CanonicalParseValidationSessionPort] = []
        self.canonical_scans: list[MalwareScanResultV1] = []
        self.results: list[CanonicalParseResultV1] = []
        self.closed = False
        self._stop_requested = Event()

    def request_stop(self) -> None:
        """取消后阻止下一项文件工作；当前边界仍由原线程完成并负责清理。"""

        self._stop_requested.set()

    def verify_identity(self) -> None:
        """逐对象打开并完成稳定摘要复核，不把整包或对象集合读入内存。"""

        self._require_open()
        self.package_handle.verify_tree_unchanged()
        for item in self.package.objects:
            self._require_open()
            with self.package_handle.open_object(item) as reader:
                if reader.size_bytes != item.size_bytes:
                    raise ImportClaimProcessorIntegrityError("来源对象大小与清单不一致")
                reader.verify_unchanged()
        self.package_handle.verify_tree_unchanged()

    def scan_raw_sources(self) -> None:
        """为每个对象执行且只执行一次原始 ClamAV，并保留同一处理器到解析阶段。"""

        self._require_open()
        if self.processors or self.raw_scans:
            raise ImportClaimProcessorIntegrityError("原始扫描阶段不得重复")
        for item in self.package.objects:
            self._require_open()
            processor = self.stack.enter_context(self.resources.source_processors.open_processor(item=item))
            if not isinstance(processor, SourceDocumentRawScanClassifyParseV1):
                raise ImportClaimProcessorIntegrityError("来源处理器类型无效")
            with self.package_handle.open_object(item) as reader:
                scan = processor.scan_raw(reader=reader, item=item)
            self.processors.append(processor)
            self.raw_scans.append(scan)
        self.package_handle.verify_tree_unchanged()

    def parse_sources(self, *, classified_at: datetime) -> None:
        """按清单顺序分类、解析并把候选固定到领取专属工作目录。"""

        self._require_open()
        if len(self.processors) != len(self.package.objects) or self.validations:
            raise ImportClaimProcessorIntegrityError("解析阶段缺少完整原始扫描集合")
        for item, processor in zip(self.package.objects, self.processors, strict=True):
            self._require_open()
            with (
                self.package_handle.open_object(item) as reader,
                processor.open_classified_candidate(reader=reader, item=item) as prepared,
            ):
                if not isinstance(prepared, ClassifiedDocumentParseCandidateV1):
                    raise ImportClaimProcessorIntegrityError("来源解析候选类型无效")
                self._require_open()
                validation = self.stack.enter_context(
                    self.resources.parse_validation.open_validation(
                        package=self.package,
                        item=item,
                        classification=prepared.classification,
                        candidate=prepared.candidate,
                        classified_at=classified_at,
                    )
                )
                if not callable(getattr(validation, "finalize", None)):
                    raise ImportClaimProcessorIntegrityError("解析结果验证会话无效")
                self.classifications.append(prepared.classification)
                self.validations.append(validation)
        self.package_handle.verify_tree_unchanged()

    def scan_and_validate_canonical_content(self, *, completed_at: datetime) -> None:
        """对完整规范正文复扫、执行安全规则并最终复核全部待提交目录的解析结果对象。"""

        self._require_open()
        expected_count = len(self.package.objects)
        if len(self.validations) != expected_count or self.results:
            raise ImportClaimProcessorIntegrityError("规范内容检查缺少完整解析集合")
        for item, raw_scan, classification, validation in zip(
            self.package.objects,
            self.raw_scans,
            self.classifications,
            self.validations,
            strict=True,
        ):
            self._require_open()
            canonical_text = validation.canonical_text
            _require_stored_content_identity(canonical_text, maximum_bytes=_CANONICAL_CONTENT_MAXIMUM_BYTES)
            with (
                self.resources.canonical_scanners.open_scanner(item=item) as scanner,
                canonical_text.open_reader() as reader,
            ):
                canonical_scan = scanner.scan(
                    reader=reader,
                    expected_digest=canonical_text.digest,
                    stage=MalwareScanStageV1.CANONICAL,
                )
            _require_canonical_scan(
                canonical_scan,
                raw_scan=raw_scan,
                content=canonical_text,
            )
            self._require_open()
            safety = self.resources.safety_analyzer.inspect(validation.iter_safety_segments())
            result = validation.finalize(
                canonical_scan=canonical_scan,
                safety=safety,
                completed_at=completed_at,
            )
            _require_canonical_parse_result(
                result,
                package=self.package,
                item=item,
                classification=classification,
            )
            self.canonical_scans.append(canonical_scan)
            self.results.append(result)
        self.package_handle.verify_tree_unchanged()

    def publication_objects(self) -> tuple[CasPublicationObjectV1, ...]:
        """只从整包完成扫描的固定结果提取完整集合，不打开或写入 CAS。"""
        self._require_open()
        if len(self.results) != len(self.package.objects) or len(self.canonical_scans) != len(self.results):
            raise ImportClaimProcessorIntegrityError("CAS 发布缺少完整验证集合")
        objects: list[CasPublicationObjectV1] = []
        for item, result in zip(self.package.objects, self.results, strict=True):
            objects.extend(
                (
                    CasPublicationObjectV1(item.sha256, item.size_bytes),
                    CasPublicationObjectV1(result.canonical_text.digest, result.canonical_text.size_bytes),
                )
            )
            objects.extend(
                CasPublicationObjectV1(material.canonical_content.digest, material.canonical_content.size_bytes)
                for material in result.materials
            )
        return normalize_cas_publication_objects_v1(objects)

    def persist_content_and_build_commit(self) -> tuple[Mapping[str, object], ...]:
        """先持久化并读回全部 raw、canonical、material 内容，再形成提交树。"""

        self._require_open()
        expected_count = len(self.package.objects)
        if len(self.results) != expected_count or len(self.canonical_scans) != expected_count:
            raise ImportClaimProcessorIntegrityError("目录提交阶段缺少完整对象结果")
        store = self.stack.enter_context(self.resources.content_stores.open_space(space_ref=self.package.space_ref))
        if not callable(getattr(store, "write", None)):
            raise ImportClaimProcessorIntegrityError("内容寻址存储无效")
        rows = [
            _object_result_envelope(
                item=item,
                raw_scan=raw_scan,
                canonical_scan=canonical_scan,
                result=result,
                result_ref_factory=self.resources.result_ref_factory,
            )
            for item, raw_scan, canonical_scan, result in zip(
                self.package.objects,
                self.raw_scans,
                self.canonical_scans,
                self.results,
                strict=True,
            )
        ]
        malware_scan_result_refs: list[str] = []
        for row in rows:
            for result_kind in (
                "raw_malware_scan_result",
                "canonical_malware_scan_result",
            ):
                scan_result = _require_mapping(row[result_kind], field_name=result_kind)
                malware_scan_result_refs.append(
                    _require_uuidv7(
                        scan_result.get("malware_scan_result_ref"),
                        field_name=f"{result_kind}.malware_scan_result_ref",
                    )
                )
        if len(malware_scan_result_refs) != len(set(malware_scan_result_refs)):
            raise ImportClaimProcessorIntegrityError("恶意内容扫描结果引用发生复用")
        for item, result in zip(
            self.package.objects,
            self.results,
            strict=True,
        ):
            self._require_open()
            with self.package_handle.open_object(item) as reader:
                _write_and_require(store, reader=reader, digest=item.sha256, size_bytes=item.size_bytes)
            self._require_open()
            with result.canonical_text.open_reader() as reader:
                _write_and_require(
                    store,
                    reader=reader,
                    digest=result.canonical_text.digest,
                    size_bytes=result.canonical_text.size_bytes,
                )
            for material in result.materials:
                self._require_open()
                with material.canonical_content.open_reader() as reader:
                    _write_and_require(
                        store,
                        reader=reader,
                        digest=material.canonical_content.digest,
                        size_bytes=material.canonical_content.size_bytes,
                    )
        self.package_handle.verify_tree_unchanged()
        return tuple(rows)

    def close(self) -> None:
        """同线程逆序关闭全部候选、工作器和空间存储上下文。"""

        if self.closed:
            return
        self.closed = True
        self.stack.close()

    def _require_open(self) -> None:
        """取消或清理开始后禁止迟到阶段继续访问领取资源。"""

        if self._stop_requested.is_set():
            raise ImportProcessingClaimLostError("资料领取处理已取消")
        if self.closed:
            raise ImportClaimProcessorIntegrityError("资料处理资源已关闭")


def _require_stage(session: ImportProcessingSessionPort, expected: ImportProcessingStageV1) -> None:
    """每个副作用阶段开始前核对数据库当前五态，不容忍跳转或额外状态。"""

    claim = session.current_claim
    if claim.processing_stage != expected.value:
        raise ImportClaimProcessorIntegrityError("资料处理数据库阶段与当前副作用不一致")


def _database_observed_at(session: ImportProcessingSessionPort) -> datetime:
    """从固定五分钟独占处理截止时间倒推出数据库 UTC 时间。"""

    expires_at = session.current_claim.processing_claim_expires_at
    if (
        not isinstance(expires_at, datetime)
        or expires_at.tzinfo is None
        or expires_at.utcoffset() != UTC.utcoffset(expires_at)
    ):
        raise ImportClaimProcessorIntegrityError("资料处理数据库时间无效")
    return expires_at - timedelta(minutes=5)


def _require_canonical_scan(
    value: MalwareScanResultV1,
    *,
    raw_scan: MalwareScanResultV1,
    content: StableStoredContentPort,
) -> None:
    """要求第二次扫描覆盖完整规范正文并保持同一扫描环境身份。"""

    if not isinstance(value, MalwareScanResultV1) or not isinstance(raw_scan, MalwareScanResultV1):
        raise ImportClaimProcessorIntegrityError("规范恶意内容扫描结果类型无效")
    if (
        value.stage is not MalwareScanStageV1.CANONICAL
        or value.input_size_bytes != content.size_bytes
        or not _is_utc_datetime(value.single_postgresql_observed_at)
        or not hmac.compare_digest(value.input_digest, content.digest)
        or not hmac.compare_digest(value.scanner_identity_digest, raw_scan.scanner_identity_digest)
        or not hmac.compare_digest(
            value.malware_signature_operation_identity_digest,
            raw_scan.malware_signature_operation_identity_digest,
        )
        or not hmac.compare_digest(value.signature_inventory_digest, raw_scan.signature_inventory_digest)
        or hmac.compare_digest(
            value.scanner_binding_record_digest,
            raw_scan.scanner_binding_record_digest,
        )
    ):
        raise ImportClaimProcessorIntegrityError("规范扫描没有绑定完整正文或当前扫描环境")


def _require_canonical_parse_result(
    value: CanonicalParseResultV1,
    *,
    package: ImmutableImportPackageV1,
    item: ImportObjectV1,
    classification: FileFormatDetectionResultV1,
) -> None:
    """独立复核四类规范字节、内容摘要、材料集合和当前来源绑定。"""

    if not isinstance(value, CanonicalParseResultV1):
        raise ImportClaimProcessorIntegrityError("解析验证端口没有返回固定结果 DTO")
    format_row = _self_digest_row(
        value.file_format_detection_result_full_canonical_bytes,
        value.file_format_detection_result_digest_input_canonical_bytes,
        digest_field="file_format_detection_result_digest",
        field_name="file_format_detection_result",
    )
    _require_exact_fields(format_row, _FORMAT_FIELDS, field_name="file_format_detection_result")
    if (
        format_row.get("package_ref") != package.package_ref
        or format_row.get("source_object_ref") != item.source_object_ref
        or format_row.get("source_byte_digest") != item.sha256
        or format_row.get("declared_media_type") != item.media_type.value
        or format_row.get("detected_media_type") != item.media_type.value
        or format_row.get("detected_format") != item.media_type.value
        or format_row.get("status") != "accepted"
        or format_row.get("finding_codes") != []
        or format_row.get("probe_inventory_digest") != classification.probe_inventory_digest
        or format_row.get("container_inventory_digest") != classification.container_inventory_digest
        or classification.status is not FileFormatDetectionStateV1.ACCEPTED
    ):
        raise ImportClaimProcessorIntegrityError("文件格式检测结果与当前分类证据不一致")
    _require_uuidv7(
        format_row.get("file_format_detection_result_ref"),
        field_name="file_format_detection_result_ref",
    )

    parse_row = _self_digest_row(
        value.document_parse_result_full_canonical_bytes,
        value.document_parse_result_digest_input_canonical_bytes,
        digest_field="document_parse_result_digest",
        field_name="document_parse_result",
    )
    _require_exact_fields(parse_row, _PARSE_FIELDS, field_name="document_parse_result")
    parser_identity = parse_row.get("parser_identity")
    if (
        type(parse_row.get("schema_version")) is not int
        or parse_row.get("schema_version") != 1
        or parse_row.get("package_ref") != package.package_ref
        or parse_row.get("source_object_ref") != item.source_object_ref
        or not is_sha256_v1(parse_row.get("input_inventory_digest"))
        or not is_sha256_v1(parse_row.get("output_inventory_digest"))
        or not is_sha256_v1(parse_row.get("parser_policy_digest"))
        or not isinstance(parser_identity, Mapping)
        or set(parser_identity) != {"artifact_digest", "coverage_contract"}
        or not is_sha256_v1(parser_identity["artifact_digest"])
        or parser_identity["coverage_contract"] != TEXT_AND_MEDIA_COVERAGE_V2
    ):
        raise ImportClaimProcessorIntegrityError("文档解析结果不允许继续资料包处理")
    _require_uuidv7(
        parse_row.get("document_parse_result_ref"),
        field_name="document_parse_result_ref",
    )
    try:
        validate_text_parse_completeness_v1(parse_row)
    except KnowledgeContractError as error:
        raise ImportClaimProcessorIntegrityError("文档文字完整性或图片限制状态不一致") from error
    _require_resource_usage(parse_row.get("resource_usage"))

    canonical_row = _self_digest_row(
        value.canonical_document_result_full_canonical_bytes,
        value.canonical_document_result_digest_input_canonical_bytes,
        digest_field="canonical_document_digest",
        field_name="canonical_document",
    )
    _require_exact_fields(canonical_row, _CANONICAL_FIELDS, field_name="canonical_document")
    _require_stored_content_identity(value.canonical_text, maximum_bytes=_CANONICAL_CONTENT_MAXIMUM_BYTES)
    if (
        canonical_row.get("source_object_ref") != item.source_object_ref
        or canonical_row.get("source_byte_digest") != item.sha256
        or canonical_row.get("document_parse_result_digest") != parse_row.get("document_parse_result_digest")
        or canonical_row.get("canonical_text_digest") != value.canonical_text.digest
        or type(canonical_row.get("canonical_text_bytes")) is not int
        or canonical_row.get("canonical_text_bytes") != value.canonical_text.size_bytes
        or not isinstance(canonical_row.get("canonical_schema"), str)
        or not canonical_row["canonical_schema"]
        or not is_sha256_v1(canonical_row.get("structure_digest"))
        or not is_sha256_v1(canonical_row.get("locator_map_digest"))
        or not is_sha256_v1(canonical_row.get("content_safety_result_digest"))
    ):
        raise ImportClaimProcessorIntegrityError("规范文档与来源、解析结果或实际正文不一致")
    canonical_ref = _require_uuidv7(
        canonical_row.get("canonical_document_ref"),
        field_name="canonical_document_ref",
    )

    if not value.materials:
        raise ImportClaimProcessorIntegrityError("解析结果没有材料")
    material_refs: list[str] = []
    alias_refs: set[str] = set()
    for material in value.materials:
        if not isinstance(material, ParsedMaterialV1):
            raise ImportClaimProcessorIntegrityError("材料结果类型无效")
        material_row = _self_digest_row(
            material.material_full_canonical_bytes,
            material.material_digest_input_canonical_bytes,
            digest_field="material_digest",
            field_name="material",
        )
        _require_exact_fields(material_row, _MATERIAL_FIELDS, field_name="material")
        _require_stored_content_identity(
            material.canonical_content,
            maximum_bytes=CANONICAL_MATERIAL_MAXIMUM_BYTES_V1,
        )
        material_ref = _require_uuidv7(material_row.get("material_ref"), field_name="material_ref")
        if (
            material_row.get("canonical_document_ref") != canonical_ref
            or material_row.get("source_version_ref") != item.source_version_ref
            or material_row.get("classification_ref") != item.classification_ref
            or material_row.get("acl_policy_ref") != item.acl_policy_ref
            or material_row.get("business_effective_at") != item.business_effective_at
            or material_row.get("business_timezone") != item.business_timezone
            or not isinstance(material_row.get("material_kind"), str)
            or material_row.get("material_kind") not in {"prose", "table"}
            or not isinstance(material_row.get("parent_locator"), Mapping)
            or material_row.get("content_digest") != material.canonical_content.digest
        ):
            raise ImportClaimProcessorIntegrityError("材料与父文档、访问规则或实际正文不一致")
        locator = _require_mapping(material_row.get("parent_locator"), field_name="parent_locator")
        byte_range = _require_mapping(locator.get("byte_range"), field_name="parent_locator.byte_range")
        start, end = byte_range.get("start_byte"), byte_range.get("end_byte_exclusive")
        if (
            locator.get("locator_kind") != "canonical_node"
            or type(start) is not int
            or type(end) is not int
            or start < 0
            or end <= start
            or end - start != material.canonical_content.size_bytes
        ):
            raise ImportClaimProcessorIntegrityError("材料发布大小与规范正文范围不一致")
        material_refs.append(material_ref)
        previous_alias: bytes | None = None
        for alias in material.identifier_aliases:
            _require_exact_fields(alias, _ALIAS_FIELDS, field_name="identifier_alias")
            alias_ref = _require_uuidv7(alias.get("alias_ref"), field_name="alias_ref")
            alias_bytes = uuid.UUID(alias_ref).bytes
            if previous_alias is not None and alias_bytes <= previous_alias:
                raise ImportClaimProcessorIntegrityError("材料标识别名未按 UUID 严格递增")
            if alias_ref in alias_refs:
                raise ImportClaimProcessorIntegrityError("材料标识别名引用重复")
            previous_alias = alias_bytes
            alias_refs.add(alias_ref)
    material_bytes = [uuid.UUID(value).bytes for value in material_refs]
    if material_bytes != sorted(set(material_bytes)):
        raise ImportClaimProcessorIntegrityError("材料引用未按 UUID 严格递增或存在重复")


def _self_digest_row(
    full_bytes: bytes,
    digest_input_bytes: bytes,
    *,
    digest_field: str,
    field_name: str,
) -> Mapping[str, object]:
    """证明完整规范字节恰好等于摘要输入增加唯一自身摘要字段。"""

    if not isinstance(full_bytes, bytes) or not isinstance(digest_input_bytes, bytes):
        raise ImportClaimProcessorIntegrityError(f"{field_name} 规范字节类型无效")
    try:
        full = decode_canonical_json_object_v1(full_bytes, field_name=field_name)
        digest_input = decode_canonical_json_object_v1(
            digest_input_bytes,
            field_name=f"{field_name}.digest_input",
        )
        validated = CanonicalSelfDigestObjectV1.from_mapping(
            full,
            digest_field=digest_field,
            field_name=field_name,
        )
    except KnowledgeContractError as error:
        raise ImportClaimProcessorIntegrityError(f"{field_name} 规范字节无效") from error
    if (
        validated.full_canonical_bytes != full_bytes
        or validated.digest_input_canonical_bytes != digest_input_bytes
        or digest_input != {key: value for key, value in full.items() if key != digest_field}
    ):
        raise ImportClaimProcessorIntegrityError(f"{field_name} 摘要输入与完整对象不一致")
    return full


def _require_stored_content_identity(value: object, *, maximum_bytes: int) -> None:
    """流式读完整内容，独立核对声明摘要、字节数和打开前后身份。"""

    digest_text = getattr(value, "digest", None)
    size_bytes = getattr(value, "size_bytes", None)
    open_reader = getattr(value, "open_reader", None)
    if (
        not is_sha256_v1(digest_text)
        or type(size_bytes) is not int
        or not 0 < size_bytes <= maximum_bytes
        or not callable(open_reader)
    ):
        raise ImportClaimProcessorIntegrityError("稳定内容对象身份无效")
    digest = sha256()
    observed = 0
    with open_reader() as reader:
        if reader.size_bytes != size_bytes:
            raise ImportClaimProcessorIntegrityError("稳定内容对象打开大小不一致")
        reader.verify_unchanged()
        for chunk in reader.iter_chunks():
            if not isinstance(chunk, bytes) or not chunk:
                raise ImportClaimProcessorIntegrityError("稳定内容对象返回了无效字节块")
            observed += len(chunk)
            if observed > size_bytes:
                raise ImportClaimProcessorIntegrityError("稳定内容对象读取超过声明大小")
            digest.update(chunk)
        reader.verify_unchanged()
    if observed != size_bytes or not hmac.compare_digest(
        f"sha256:{digest.hexdigest()}",
        digest_text,
    ):
        raise ImportClaimProcessorIntegrityError("稳定内容对象摘要或完整字节数不一致")


def _require_resource_usage(value: object) -> None:
    """核对解析资源字段与当前固定上限。"""

    row = _require_mapping(value, field_name="resource_usage")
    _require_exact_fields(row, _RESOURCE_FIELDS, field_name="resource_usage")
    values = {key: _require_uint(row.get(key), field_name=f"resource_usage.{key}") for key in _RESOURCE_FIELDS}
    if (
        values["elapsed_ms"] > 600_000
        or values["output_bytes"] > _CANONICAL_CONTENT_MAXIMUM_BYTES
        or values["peak_rss_bytes"] > 8_589_934_592
        or values["peak_temp_bytes"] > 2_147_483_648
    ):
        raise ImportClaimProcessorIntegrityError("解析资源使用超过冻结上限")


def _write_and_require(
    store: ContentAddressedStorePort,
    *,
    reader: StableObjectReaderPort,
    digest: str,
    size_bytes: int,
) -> None:
    """要求 CAS 返回值逐项等于实际输入，不接受仅声称成功的浅层适配器。"""

    result = store.write(
        reader=reader,
        expected_digest=digest,
        expected_size_bytes=size_bytes,
    )
    if result.content_ref != digest or result.digest != digest or result.size_bytes != size_bytes:
        raise ImportClaimProcessorIntegrityError("内容寻址写入结果与实际输入不一致")
    open_stored = getattr(store, "open", None)
    if not callable(open_stored):
        raise ImportClaimProcessorIntegrityError("内容寻址存储没有独立读回能力")
    with open_stored(
        expected_digest=digest,
        expected_size_bytes=size_bytes,
    ) as stored:
        observed = sha256()
        observed_size = 0
        stored.verify_unchanged()
        for chunk in stored.iter_chunks():
            if not isinstance(chunk, bytes) or not chunk:
                raise ImportClaimProcessorIntegrityError("内容寻址存储读回字节块无效")
            observed.update(chunk)
            observed_size += len(chunk)
            if observed_size > size_bytes:
                raise ImportClaimProcessorIntegrityError("内容寻址存储读回超过声明大小")
        stored.verify_unchanged()
    if observed_size != size_bytes or not hmac.compare_digest(
        f"sha256:{observed.hexdigest()}",
        digest,
    ):
        raise ImportClaimProcessorIntegrityError("内容寻址存储正式对象读回不一致")


def _object_result_envelope(
    *,
    item: ImportObjectV1,
    raw_scan: MalwareScanResultV1,
    canonical_scan: MalwareScanResultV1,
    result: CanonicalParseResultV1,
    result_ref_factory: Callable[[], str],
) -> Mapping[str, object]:
    """形成 PostgreSQL 最终事务唯一接受的对象嵌套结果树。"""

    return {
        "source_object_ref": item.source_object_ref,
        "raw_malware_scan_result": _scan_result(
            item=item,
            scan=raw_scan,
            result_ref_factory=result_ref_factory,
        ),
        "file_format_detection_result": {
            "full_canonical_bytes_hex": (result.file_format_detection_result_full_canonical_bytes.hex()),
            "digest_input_canonical_bytes_hex": (
                result.file_format_detection_result_digest_input_canonical_bytes.hex()
            ),
        },
        "document_parse_result": {
            "full_canonical_bytes_hex": result.document_parse_result_full_canonical_bytes.hex(),
            "digest_input_canonical_bytes_hex": (result.document_parse_result_digest_input_canonical_bytes.hex()),
        },
        "canonical_malware_scan_result": _scan_result(
            item=item,
            scan=canonical_scan,
            result_ref_factory=result_ref_factory,
        ),
        "canonical_document_result": {
            "full_canonical_bytes_hex": result.canonical_document_result_full_canonical_bytes.hex(),
            "digest_input_canonical_bytes_hex": (result.canonical_document_result_digest_input_canonical_bytes.hex()),
        },
        "material_results": [
            {
                "full_canonical_bytes_hex": material.material_full_canonical_bytes.hex(),
                "digest_input_canonical_bytes_hex": (material.material_digest_input_canonical_bytes.hex()),
                "identifier_aliases": [dict(alias) for alias in material.identifier_aliases],
            }
            for material in result.materials
        ],
    }


def _scan_result(
    *,
    item: ImportObjectV1,
    scan: MalwareScanResultV1,
    result_ref_factory: Callable[[], str],
) -> Mapping[str, object]:
    """把已独立核对的完整扫描结果转换为数据库固定字段集。"""

    if not isinstance(scan, MalwareScanResultV1):
        raise ImportClaimProcessorIntegrityError("恶意内容扫描结果类型无效")
    return {
        "malware_scan_result_ref": _require_uuidv7(
            result_ref_factory(),
            field_name="malware_scan_result_ref",
        ),
        "source_object_ref": item.source_object_ref,
        "scan_stage": scan.stage.value,
        "malware_signature_operation_identity_digest": (scan.malware_signature_operation_identity_digest),
        "input_digest": scan.input_digest,
        "state": "clean",
        "result_code": None,
        "single_postgresql_observed_at": _canonical_utc_microseconds(
            scan.single_postgresql_observed_at,
        ),
    }


def _canonical_utc_microseconds(value: datetime) -> str:
    """把已核对的数据库时间写成 PostgreSQL 提交合同要求的唯一文本形式。"""

    if not _is_utc_datetime(value):
        raise ImportClaimProcessorIntegrityError("恶意内容扫描数据库时间无效")
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _is_utc_datetime(value: object) -> bool:
    """拒绝无时区或非零偏移的扫描时间。"""

    return isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() == timedelta(0)


def _require_mapping(value: object, *, field_name: str) -> Mapping[str, object]:
    """返回只有文本键的映射。"""

    if not isinstance(value, Mapping):
        raise ImportClaimProcessorIntegrityError(f"{field_name} 不是规范对象")
    result: dict[str, object] = {}
    for key, nested in value.items():
        if not isinstance(key, str):
            raise ImportClaimProcessorIntegrityError(f"{field_name} 不是规范对象")
        result[key] = nested
    return result


def _require_exact_fields(
    value: Mapping[str, object],
    expected: frozenset[str],
    *,
    field_name: str,
) -> None:
    """拒绝任何缺字段、额外字段和兼容扩展。"""

    if frozenset(value) != expected:
        raise ImportClaimProcessorIntegrityError(f"{field_name} 字段集合不一致")


def _require_uint(value: object, *, field_name: str) -> int:
    """返回 PostgreSQL bigint 可保存的非布尔无符号整数。"""

    if type(value) is not int or not 0 <= value <= (1 << 63) - 1:
        raise ImportClaimProcessorIntegrityError(f"{field_name} 不是允许的非负整数")
    return value


def _require_uuidv7(value: object, *, field_name: str) -> str:
    """返回规范小写 RFC 9562 UUIDv7。"""

    if not isinstance(value, str):
        raise ImportClaimProcessorIntegrityError(f"{field_name} 不是 UUIDv7")
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        raise ImportClaimProcessorIntegrityError(f"{field_name} 不是 UUIDv7") from None
    if parsed.version != 7 or parsed.variant != uuid.RFC_4122 or str(parsed) != value:
        raise ImportClaimProcessorIntegrityError(f"{field_name} 不是规范 UUIDv7")
    return value
