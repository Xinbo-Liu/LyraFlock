"""上传旅程的扫描、解析和宿主文件边界替身；导入编排、目录提交及阶段事件使用真实实现。"""

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent_contracts.knowledge.primitives import new_uuidv7_v1
from business_workbench.uploads import UploadStore
from knowledge_base.application.import_processing.claim_processor import (
    ImportClaimProcessingResourcesV1,
    KnowledgeImportClaimProcessorV1,
)
from knowledge_base.application.import_processing.content_safety import (
    CanonicalContentSafetyAnalyzerV1,
    CanonicalSafetySegmentV1,
)
from knowledge_base.application.import_processing.format_classifier import (
    FileFormatDetectionResultV1,
    FileFormatDetectionStateV1,
)
from knowledge_base.application.import_processing.source_document_processing import SourceDocumentRawScanClassifyParseV1
from knowledge_base.domain.import_processing.imports import ImmutableImportPackageV1, ImportObjectV1
from knowledge_base.ports.document_processing import MalwareScanResultV1, MalwareScanStageV1
from knowledge_base.ports.imports import ContentAddressedWriteResultV1, StableObjectReaderPort
from tests.unit.knowledge_base.import_processing._canonical_result_test_support import (
    _Candidate,
    _digest,
    _MemoryReader,
    _parse_result,
    _StoredContent,
)
from tests.unit.knowledge_base.query._knowledge_query_service_test_support import _BODY


class SimulatedImportEnvironment:
    """仅对本次上传的真实字节模拟固定宿主复制和执行边界，不接触部署目录。"""

    def __init__(self, store: UploadStore) -> None:
        self.store = store
        self.account_ref = ""
        self.packages: dict[str, ImmutableImportPackageV1] = {}
        self.contents: dict[str, bytes] = {}
        self.events: list[str] = []

    async def prepare(self, upload_ref: str) -> str:
        """从真实暂存账本获取规范包，并核对全部上传字节。"""
        _, package = await self.store.import_request(upload_ref, self.account_ref)
        for item in package.objects:
            raw = (self.store.root / upload_ref / item.relative_path).read_bytes()
            assert len(raw) == item.size_bytes and _digest(raw) == item.sha256
        self.packages[package.manifest_digest] = package
        return package.manifest_digest

    @contextmanager
    def open_unique_package(self, *, space_ref: str, manifest_digest: str) -> Iterator[Any]:
        """稳定包句柄保留真实上传文件，整个领取期间重复核对清单和内容。"""
        package = self.packages[manifest_digest]
        assert package.space_ref == space_ref
        yield _Package(package, self.store.root / package.package_ref)

    @asynccontextmanager
    async def open_unique_claim(self, **_identity: str) -> AsyncIterator[KnowledgeImportClaimProcessorV1]:
        """使用实际包处理器执行阶段推进、内容安全及完整提交树校验。"""
        yield KnowledgeImportClaimProcessorV1(resources=ImportClaimProcessingResourcesV1(
            source_processors=self,
            parse_validation=self,
            canonical_scanners=self,
            safety_analyzer=CanonicalContentSafetyAnalyzerV1(),
            content_stores=self,
            result_ref_factory=new_uuidv7_v1,
        ))

    @contextmanager
    def open_processor(self, *, item: ImportObjectV1) -> Iterator[SourceDocumentRawScanClassifyParseV1]:
        """来源应用编排保持真实，替换其扫描、格式识别及解析执行端口。"""
        yield SourceDocumentRawScanClassifyParseV1(malware_scanner=self, format_classifier=self, document_parser=self)

    def scan(self, *, reader: StableObjectReaderPort, expected_digest: str,
             stage: MalwareScanStageV1) -> MalwareScanResultV1:
        """完整读取并核对输入摘要，返回确定性干净扫描身份。"""
        assert _digest(b"".join(reader.iter_chunks())) == expected_digest
        self.events.append(stage.value)
        return MalwareScanResultV1(
            stage=stage, input_digest=expected_digest, input_size_bytes=reader.size_bytes,
            scanner_identity_digest="sha256:" + "4" * 64,
            malware_signature_operation_identity_digest="sha256:" + "b" * 64,
            signature_inventory_digest="sha256:" + "5" * 64,
            scanner_binding_record_digest="sha256:" + ("6" if stage is MalwareScanStageV1.RAW else "a") * 64,
            single_postgresql_observed_at=datetime.now(UTC),
        )

    def classify(self, *, reader: StableObjectReaderPort, item: ImportObjectV1) -> FileFormatDetectionResultV1:
        """只接受本模拟明确提供的 PDF 字节，不读取真实文件或执行外部分类器。"""
        assert b"".join(reader.iter_chunks()).startswith(b"%PDF-")
        return FileFormatDetectionResultV1(
            status=FileFormatDetectionStateV1.ACCEPTED, source_byte_digest=item.sha256,
            declared_media_type=item.media_type, detected_media_type=item.media_type,
            finding_codes=(), probe_inventory_digest="sha256:" + "7" * 64, container_inventory_digest=None,
        )

    @contextmanager
    def open_candidate(self, *, reader: StableObjectReaderPort, item: ImportObjectV1,
                       detected_format: Any) -> Iterator[Any]:
        """返回绑定真实来源摘要的合成候选，后续验证仍消费此候选。"""
        assert detected_format and _digest(b"".join(reader.iter_chunks())) == item.sha256
        yield _Candidate(item, b"simulated-publication-parser")

    @contextmanager
    def open_validation(self, *, package: ImmutableImportPackageV1, item: ImportObjectV1,
                        classification: FileFormatDetectionResultV1, candidate: Any,
                        classified_at: datetime) -> Iterator[Any]:
        """合成规范化结果；应用处理器和 PostgreSQL 再次独立核对字段、摘要及引用。"""
        assert classified_at.tzinfo is not None and classification.source_byte_digest == item.sha256
        assert b"".join(candidate.iter_chunks()) == b"simulated-publication-parser"
        yield _Validation(package, item, self.events)

    @contextmanager
    def open_scanner(self, *, item: ImportObjectV1) -> Iterator[Any]:
        """完整规范正文复扫与原文件扫描复用同一确定性环境身份。"""
        assert item
        yield self

    @contextmanager
    def open_space(self, *, space_ref: str) -> Iterator[Any]:
        """内存内容存储限定本环境已接收的空间，实际提交前必须写入并回读字节。"""
        assert any(package.space_ref == space_ref for package in self.packages.values())
        yield self

    def write(self, *, reader: StableObjectReaderPort, expected_digest: str,
              expected_size_bytes: int) -> ContentAddressedWriteResultV1:
        """按摘要保存不可变字节，覆盖或大小不符均失败。"""
        raw = b"".join(reader.iter_chunks())
        assert len(raw) == expected_size_bytes and _digest(raw) == expected_digest
        assert self.contents.setdefault(expected_digest, raw) == raw
        return ContentAddressedWriteResultV1(expected_digest, expected_digest, len(raw))

    @contextmanager
    def open(self, *, expected_digest: str, expected_size_bytes: int) -> Iterator[StableObjectReaderPort]:
        """模拟持久边界独立回读，不能只返回此前的成功标志。"""
        raw = self.contents[expected_digest]
        assert len(raw) == expected_size_bytes and _digest(raw) == expected_digest
        yield _MemoryReader(raw)


class _Package:
    """真实暂存文件的稳定只读包句柄。"""

    def __init__(self, package: ImmutableImportPackageV1, root: Path) -> None:
        self.package, self.root = package, root

    def verify_tree_unchanged(self) -> None:
        """每个边界重新核对上传清单与文件字节。"""
        assert (self.root / "manifest.json").read_bytes() == self.package.manifest_canonical_bytes
        for item in self.package.objects:
            assert _digest((self.root / item.relative_path).read_bytes()) == item.sha256

    @contextmanager
    def open_object(self, item: ImportObjectV1) -> Iterator[StableObjectReaderPort]:
        """逐个打开当前清单对象，并在退出后核对整个包。"""
        assert item in self.package.objects
        self.verify_tree_unchanged()
        yield _MemoryReader((self.root / item.relative_path).read_bytes())
        self.verify_tree_unchanged()


class _Validation:
    """把确定性解析结果交给真实包处理器与目录提交校验。"""

    def __init__(self, package: ImmutableImportPackageV1, item: ImportObjectV1, events: list[str]) -> None:
        self.package, self.item = package, item
        self.canonical_text = _StoredContent((_BODY * 2).encode(), events, "canonical")
        self.material_ref = new_uuidv7_v1()

    def iter_safety_segments(self) -> Iterator[CanonicalSafetySegmentV1]:
        """内容安全规则实际消费整个合成材料。"""
        yield CanonicalSafetySegmentV1(self.material_ref, self.canonical_text.value)

    def finalize(self, *, canonical_scan: MalwareScanResultV1, safety: Any, completed_at: datetime) -> Any:
        """仅在复扫和内容安全结果存在时返回规范解析集合。"""
        assert canonical_scan.input_digest == self.canonical_text.digest and safety and completed_at.tzinfo
        return _parse_result(package=self.package, item=self.item, canonical=self.canonical_text,
                             material=self.canonical_text, material_ref=self.material_ref)
