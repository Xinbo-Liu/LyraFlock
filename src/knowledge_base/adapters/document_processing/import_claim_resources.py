"""组合资料领取专属的宿主扫描、Docling 验证与内容存储适配器。"""

from __future__ import annotations

import os
import stat
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Protocol

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_CAS_ROOT_PATH
from agent_contracts.knowledge.primitives import KnowledgeContractError, new_uuidv7_v1
from host_filesystem.file_identity import is_host_absolute_path_v1
from knowledge_base.adapters.document_processing.docling_candidate import (
    PosixDoclingCandidateValidationV1,
)
from knowledge_base.adapters.document_processing.document_parser import (
    DoclingDescriptorParserV1,
    PikepdfDescriptorStructureVerifierV1,
)
from knowledge_base.adapters.filesystem.content_addressed_store import (
    PosixContentAddressedStore,
    Sha256TwoLevelContentAddressedPathPolicyV1,
)
from knowledge_base.application.import_processing.claim_processor import (
    CanonicalMalwareScannerFactoryPort,
    ContentAddressedStoreFactoryPort,
    ImportClaimProcessingResourcesV1,
    ImportClaimResourceFactoryPort,
    SourceDocumentProcessorFactoryPort,
)
from knowledge_base.application.import_processing.content_safety import (
    CanonicalContentSafetyAnalyzerV1,
)
from knowledge_base.application.import_processing.format_classifier import (
    DeterministicFileFormatClassifierV1,
    FileFormatDetectionResultV1,
    PDFStructureEvidenceV1,
)
from knowledge_base.application.import_processing.source_document_processing import (
    SourceDocumentRawScanClassifyParseV1,
)
from knowledge_base.domain.execution.storage_capacity import StorageCapacityProfileV1
from knowledge_base.domain.foundation.canonical import is_sha256_v1
from knowledge_base.domain.foundation.cas_space import canonical_space_cas_leaf_v1
from knowledge_base.domain.import_processing.document_parser import DocumentParserActionV1
from knowledge_base.domain.import_processing.imports import ImportObjectV1
from knowledge_base.ports.content import ContentAddressedStorePort
from knowledge_base.ports.document_processing import (
    DetectedDocumentFormatBindingV1,
    DoclingTaskBrokerPort,
    DocumentParseCandidatePort,
    DocumentParserPort,
    MalwareScanStageV1,
    MalwareScanTaskPort,
)
from knowledge_base.ports.imports import StableObjectReaderPort
from knowledge_base.ports.storage_capacity import StorageCapacityObservationPort

__all__ = [
    "BrokeredSourceDocumentProcessorFactoryV1",
    "PosixContentAddressedStoreFactoryV1",
    "PosixImportClaimResourceFactoryV1",
]

# 父容器已挂载仅当前任务身份可写的 0700 tmpfs；每次领取仍创建独立私有子目录。
_DEFAULT_WORK_ROOT = Path("/tmp")
_DEFAULT_CAS_ROOT = Path(KNOWLEDGE_CAS_ROOT_PATH)


class _FormatClassifierPort(Protocol):
    def classify(
        self,
        *,
        reader: StableObjectReaderPort,
        item: ImportObjectV1,
    ) -> FileFormatDetectionResultV1: ...


class _BrokeredDocumentParserV1(DocumentParserPort):
    """只在分类通过后启动一次 Docling，并让输出 FD 存续到父进程复制完成。"""

    def __init__(
        self,
        *,
        broker: DoclingTaskBrokerPort,
        parser_identity_digest: str,
        parser_policy_digest: str,
    ) -> None:
        self._broker = broker
        self._parser_identity_digest = parser_identity_digest
        self._parser_policy_digest = parser_policy_digest
        self._used = False

    @contextmanager
    def open_candidate(
        self,
        *,
        reader: StableObjectReaderPort,
        item: ImportObjectV1,
        detected_format: DetectedDocumentFormatBindingV1,
    ) -> Iterator[DocumentParseCandidatePort]:
        if self._used:
            raise KnowledgeContractError("文档解析器实例不得复用")
        self._used = True
        with self._broker.open_transport(action=DocumentParserActionV1.DOCLING_PARSE) as transport:
            parser = DoclingDescriptorParserV1(
                transport=transport,
                parser_identity_digest=self._parser_identity_digest,
                parser_policy_digest=self._parser_policy_digest,
            )
            with parser.open_candidate(
                reader=reader,
                item=item,
                detected_format=detected_format,
            ) as candidate:
                yield candidate


class _BrokeredPDFStructureVerifierV1:
    """为每份 PDF 打开独立 pikepdf 深检任务，不复用 Docling 解析结果。"""

    def __init__(
        self,
        *,
        broker: DoclingTaskBrokerPort,
        pdf_structure_runtime_identity_digest: str,
    ) -> None:
        self._broker = broker
        self._pdf_structure_runtime_identity_digest = _require_digest(pdf_structure_runtime_identity_digest)

    def verify(
        self,
        *,
        reader: StableObjectReaderPort,
        item: ImportObjectV1,
    ) -> PDFStructureEvidenceV1:
        with self._broker.open_transport(action=DocumentParserActionV1.PDF_STRUCTURE_VERIFY) as transport:
            return PikepdfDescriptorStructureVerifierV1(
                transport=transport,
                pdf_structure_runtime_identity_digest=self._pdf_structure_runtime_identity_digest,
            ).verify(reader=reader, item=item)


class BrokeredSourceDocumentProcessorFactoryV1(SourceDocumentProcessorFactoryPort):
    """所有支持格式共用的原始扫描、分类和解析具体工厂。"""

    def __init__(
        self,
        *,
        broker: DoclingTaskBrokerPort,
        malware_tasks: MalwareScanTaskPort,
        format_classifier: _FormatClassifierPort,
        parser_identity_digest: str,
        parser_policy_digest: str,
    ) -> None:
        """绑定当前父任务的内容 broker、扫描任务、分类器和两项解析制品身份。

        参数:
            broker（DoclingTaskBrokerPort）表示按动作打开独立 PDF 深验或 Docling 子任务的宿主代理。
            malware_tasks（MalwareScanTaskPort）表示为每个原始来源打开一次 ClamAV 扫描的宿主端口。
            format_classifier（_FormatClassifierPort）表示从稳定来源句柄识别真实文件格式的分类器。
            parser_identity_digest（str）表示锁定文档解析运行时的带前缀 SHA-256。
            parser_policy_digest（str）表示锁定解析规则正文的带前缀 SHA-256。
        """

        if not callable(getattr(broker, "open_transport", None)):
            raise TypeError("文档解析任务 broker 无效")
        if not callable(getattr(format_classifier, "classify", None)):
            raise TypeError("格式分类器无效")
        self._broker = broker
        if not callable(getattr(malware_tasks, "open_scanner", None)):
            raise TypeError("宿主恶意内容扫描任务端口无效")
        self._malware_tasks = malware_tasks
        self._classifier = format_classifier
        self._parser_identity_digest = _require_digest(parser_identity_digest)
        self._parser_policy_digest = _require_digest(parser_policy_digest)

    @contextmanager
    def open_processor(self, *, item: ImportObjectV1) -> Iterator[SourceDocumentRawScanClassifyParseV1]:
        """为一个清单来源组合不可复用的原始扫描、格式分类和解析处理器。

        参数:
            item（ImportObjectV1）表示当前处理器唯一服务的清单来源对象。

        产出:
            SourceDocumentRawScanClassifyParseV1: 仅产生一个绑定独立扫描器与内容子任务代理的处理器。
        """

        if not isinstance(item, ImportObjectV1):
            raise KnowledgeContractError("来源对象无效")
        with self._malware_tasks.open_scanner(
            item=item,
            stage=MalwareScanStageV1.RAW,
        ) as malware_scanner:
            yield SourceDocumentRawScanClassifyParseV1(
                malware_scanner=malware_scanner,
                format_classifier=self._classifier,
                document_parser=_BrokeredDocumentParserV1(
                    broker=self._broker,
                    parser_identity_digest=self._parser_identity_digest,
                    parser_policy_digest=self._parser_policy_digest,
                ),
            )


class PosixContentAddressedStoreFactoryV1(ContentAddressedStoreFactoryPort):
    """只把空间 UUID 映射到冻结的 CAS 根模板，不接受调用方路径。"""

    def __init__(
        self, *, root: Path = _DEFAULT_CAS_ROOT,
        capacity_profile: StorageCapacityProfileV1 = StorageCapacityProfileV1.PRODUCTION,
    ) -> None:
        """绑定所有空间 CAS 的部署总根，具体空间只能由规范 UUID 派生。

        参数:
            root（Path）表示部署挂载且不得由业务请求覆盖的 POSIX 绝对 CAS 总根。
            capacity_profile（StorageCapacityProfileV1）表示密封父任务提供的容量策略。
        """

        if not isinstance(root, Path) or not is_host_absolute_path_v1(root):
            raise KnowledgeContractError("CAS 总根必须是绝对 Path")
        self._root = root
        self._capacity_profile = capacity_profile

    @contextmanager
    def open_space(self, *, space_ref: str) -> Iterator[ContentAddressedStorePort]:
        """把规范空间引用映射到独占 CAS 根并绑定冻结路径策略。

        参数:
            space_ref（str）表示数据库已绑定且必须为规范 UUIDv7 的知识空间引用。

        产出:
            ContentAddressedStorePort: 仅产生一个无法越出该空间目录的 POSIX 内容存储。
        """

        normalized = canonical_space_cas_leaf_v1(space_ref)
        yield PosixContentAddressedStore(
            root=self._root / normalized,
            path_policy=Sha256TwoLevelContentAddressedPathPolicyV1(),
            capacity_profile=self._capacity_profile,
        )


class PosixImportClaimResourceFactoryV1(ImportClaimResourceFactoryPort):
    """为一个领取创建私有父验证目录，并组合唯一生产资料处理依赖。"""

    def __init__(
        self,
        *,
        docling_tasks: DoclingTaskBrokerPort,
        malware_tasks: MalwareScanTaskPort,
        canonical_scanners: CanonicalMalwareScannerFactoryPort,
        classifier_identity_digest: str,
        pdf_structure_runtime_identity_digest: str,
        parser_identity_digest: str,
        parser_policy_digest: str,
        storage_capacity: StorageCapacityObservationPort,
        capacity_profile: StorageCapacityProfileV1 = StorageCapacityProfileV1.PRODUCTION,
        work_root: Path = _DEFAULT_WORK_ROOT,
        cas_root: Path = _DEFAULT_CAS_ROOT,
        identity_factory: Callable[[], str] | None = None,
    ) -> None:
        """绑定创建一次领取专属处理环境所需的全部生产边界与制品身份。

        参数:
            docling_tasks（DoclingTaskBrokerPort）表示启动无网络文档解析与 PDF 深验子任务的宿主代理。
            malware_tasks（MalwareScanTaskPort）表示扫描每个原始来源对象的宿主 ClamAV 端口。
            canonical_scanners（CanonicalMalwareScannerFactoryPort）表示扫描解析后完整规范正文的工厂。
            classifier_identity_digest（str）表示锁定格式分类器实现与规则的 SHA-256。
            pdf_structure_runtime_identity_digest（str）表示锁定 PDF 深验运行时的 SHA-256。
            parser_identity_digest（str）表示锁定文档解析运行时的 SHA-256。
            parser_policy_digest（str）表示锁定文档解析规则的 SHA-256。
            storage_capacity（StorageCapacityObservationPort）表示实际 CAS 挂载的即时容量，供领取及候选新增落盘共用。
            capacity_profile（StorageCapacityProfileV1）表示密封父任务提供且与观测端口一致的容量策略。
            work_root（Path）表示部署提供且每次领取在其下创建私有子目录的绝对工作根。
            cas_root（Path）表示部署提供且按知识空间进一步隔离的绝对 CAS 总根。
            identity_factory（Callable[[], str] | None）表示可选的 UUIDv7 结果引用来源；为空时使用安全随机来源。
        """

        if not isinstance(work_root, Path) or not is_host_absolute_path_v1(work_root):
            raise KnowledgeContractError("资料领取工作根必须是绝对 Path")
        if not callable(getattr(docling_tasks, "open_transport", None)):
            raise KnowledgeContractError("Docling 任务端口不可用")
        if not callable(getattr(malware_tasks, "open_scanner", None)):
            raise KnowledgeContractError("宿主恶意内容扫描任务端口不可用")
        if not callable(getattr(canonical_scanners, "open_scanner", None)):
            raise KnowledgeContractError("规范正文扫描任务端口不可用")
        self._docling_tasks = docling_tasks
        self._malware_tasks = malware_tasks
        self._canonical_scanners = canonical_scanners
        self._classifier_identity_digest = _require_digest(classifier_identity_digest)
        self._pdf_structure_runtime_identity_digest = _require_digest(pdf_structure_runtime_identity_digest)
        self._parser_identity_digest = _require_digest(parser_identity_digest)
        self._parser_policy_digest = _require_digest(parser_policy_digest)
        self._work_root = work_root
        self._storage_capacity = storage_capacity
        self._stores = PosixContentAddressedStoreFactoryV1(root=cas_root, capacity_profile=capacity_profile)
        self._identity_factory = identity_factory or _new_uuidv7

    @asynccontextmanager
    async def open_unique_resources(
        self,
        *,
        operation_ref: str,
        package_ref: str,
        claim_ref: str,
    ) -> AsyncIterator[ImportClaimProcessingResourcesV1]:
        """为互异的操作、包和领取引用创建私有目录及不可复用处理依赖。

        参数:
            operation_ref（str）表示数据库已受理的资料导入操作 UUIDv7。
            package_ref（str）表示当前不可变导入包的 UUIDv7。
            claim_ref（str）表示数据库签发且只供本次处理使用的领取 UUIDv7。

        产出:
            ImportClaimProcessingResourcesV1: 仅产生一个绑定专属目录、代理、扫描器和空间 CAS 的资源集合。

        副作用:
            进入时创建权限为 0700 的领取目录，退出时仅删除本次已清空的精确目录。
        """

        identities = tuple(_require_uuidv7(value) for value in (operation_ref, package_ref, claim_ref))
        if len(set(identities)) != 3:
            raise KnowledgeContractError("资料领取身份不得复用")
        _require_private_root(self._work_root)
        directory = self._work_root / f"{identities[0]}-{identities[1]}-{identities[2]}"
        self._storage_capacity.observe_capacity().require_persistent_write()
        try:
            directory.mkdir(mode=0o700)
        except OSError as error:
            raise KnowledgeContractError("资料领取工作目录创建失败") from error
        try:
            format_classifier = DeterministicFileFormatClassifierV1(
                pdf_structure_verifier=_BrokeredPDFStructureVerifierV1(
                    broker=self._docling_tasks,
                    pdf_structure_runtime_identity_digest=self._pdf_structure_runtime_identity_digest,
                )
            )
            source_processors = BrokeredSourceDocumentProcessorFactoryV1(
                broker=self._docling_tasks,
                malware_tasks=self._malware_tasks,
                format_classifier=format_classifier,
                parser_identity_digest=self._parser_identity_digest,
                parser_policy_digest=self._parser_policy_digest,
            )
            yield ImportClaimProcessingResourcesV1(
                source_processors=source_processors,
                parse_validation=PosixDoclingCandidateValidationV1(
                    storage_capacity=self._storage_capacity,
                    work_directory=directory,
                    classifier_identity_digest=self._classifier_identity_digest,
                    identity_ref_factory=self._identity_factory,
                ),
                canonical_scanners=self._canonical_scanners,
                safety_analyzer=CanonicalContentSafetyAnalyzerV1(),
                content_stores=self._stores,
                result_ref_factory=self._identity_factory,
            )
        finally:
            _remove_empty_claim_directory(directory)


def _require_private_root(path: Path) -> None:
    try:
        identity = path.stat(follow_symlinks=False)
    except OSError as error:
        raise KnowledgeContractError("资料领取工作根不可用") from error
    if (
        os.name != "posix"
        or not stat.S_ISDIR(identity.st_mode)
        or identity.st_uid != os.geteuid()
        or identity.st_gid != os.getegid()
        or stat.S_IMODE(identity.st_mode) != 0o700
    ):
        raise KnowledgeContractError("资料领取工作根身份或权限无效")


def _remove_empty_claim_directory(path: Path) -> None:
    try:
        if tuple(path.iterdir()):
            raise KnowledgeContractError("资料领取清理发现未登记残留")
        path.rmdir()
    except KnowledgeContractError:
        raise
    except OSError as error:
        raise KnowledgeContractError("资料领取工作目录清理失败") from error


def _require_digest(value: object) -> str:
    if not is_sha256_v1(value):
        raise KnowledgeContractError("制品或策略摘要无效")
    return value


def _require_uuidv7(value: object) -> str:
    if not isinstance(value, str):
        raise KnowledgeContractError("资料处理引用必须为 UUIDv7")
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        raise KnowledgeContractError("资料处理引用必须为 UUIDv7") from None
    if parsed.version != 7 or parsed.variant != uuid.RFC_4122 or str(parsed) != value:
        raise KnowledgeContractError("资料处理引用必须为规范 UUIDv7")
    return value


def _new_uuidv7() -> str:
    try:
        return new_uuidv7_v1()
    except ValueError:
        raise KnowledgeContractError("资料处理时钟不可用") from None
