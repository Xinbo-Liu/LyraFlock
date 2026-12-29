"""来源文件扫描与隔离解析使用的供应商中立端口。"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from knowledge_base.domain.import_processing.diagnostics import DocumentIssueV1
from knowledge_base.domain.import_processing.document_parser import DocumentParserActionV1
from knowledge_base.domain.import_processing.imports import ImportMediaTypeV1, ImportObjectV1
from knowledge_base.ports.imports import StableObjectReaderPort

__all__ = [
    "DetectedDocumentFormatBindingV1",
    "DocumentContentRejected",
    "DocumentParseCandidateMetadataV1",
    "DocumentParseCandidatePort",
    "DocumentParserOutputPort",
    "DocumentParserPort",
    "DoclingTaskBrokerPort",
    "DoclingTaskExchangeV1",
    "DoclingTaskTransportPort",
    "MalwareScanResultV1",
    "MalwareScannerPort",
    "MalwareScanTaskPort",
    "MalwareScanTimeObservationDescriptorPort",
    "MalwareScanTimeObservationProviderPort",
    "MalwareScanStageV1",
]


class DocumentProcessingFailure(RuntimeError):
    """解析执行失败的中立端口异常；可附安全位置，不能附供应商异常文本。"""

    def __init__(self, failure_code: str, *, issue: DocumentIssueV1 | None = None) -> None:
        super().__init__(failure_code)
        self.failure_code = failure_code
        self.issue = issue


class DocumentContentRejected(RuntimeError):
    """扫描器确认来源或规范内容不能继续资料导入处理。"""

    def __init__(self, failure_codes: tuple[str, ...], *, issue: DocumentIssueV1 | None = None) -> None:
        """只保留不含原文、路径或供应商诊断的稳定失败码。

        参数:
            failure_codes（tuple[str, ...]）表示允许当前执行路径映射的封闭失败码集合。
        """

        if not failure_codes or tuple(sorted(set(failure_codes))) != failure_codes:
            raise ValueError("内容拒绝码必须非空、排序且不重复")
        super().__init__(failure_codes[0])
        self.failure_codes = failure_codes
        self.issue = issue


class MalwareScanStageV1(StrEnum):
    """区分原始来源文件和后续规范化输出的完整字节扫描。"""

    RAW = "raw"
    CANONICAL = "canonical"


@dataclass(frozen=True, slots=True)
class MalwareScanResultV1:
    """扫描端口覆盖完整输入后返回的操作级恶意内容检查结果。"""

    stage: MalwareScanStageV1
    input_digest: str
    input_size_bytes: int
    scanner_identity_digest: str
    malware_signature_operation_identity_digest: str
    signature_inventory_digest: str
    scanner_binding_record_digest: str
    single_postgresql_observed_at: datetime


@dataclass(frozen=True, slots=True)
class DetectedDocumentFormatBindingV1:
    """解析请求只携带分类器已确认的格式和结构盘点摘要。"""

    media_type: ImportMediaTypeV1
    source_byte_digest: str
    probe_inventory_digest: str
    container_inventory_digest: str | None


@dataclass(frozen=True, slots=True)
class DocumentParseCandidateMetadataV1:
    """解析工作任务声明的来源绑定与资源计数，不等同于正式文档解析结果。"""

    source_object_ref: str
    input_digest: str
    media_type: ImportMediaTypeV1
    probe_inventory_digest: str
    container_inventory_digest: str | None
    parser_identity_digest: str
    parser_policy_digest: str
    output_digest: str
    output_size_bytes: int
    page_count: int
    part_count: int
    block_count: int
    table_count: int
    media_count: int
    sheet_count: int
    nonempty_cell_count: int
    relationship_count: int


class DocumentParseCandidatePort(StableObjectReaderPort, Protocol):
    """父进程已核对文件身份和摘要、但尚未采信内容语义的稳定解析输出。

    候选直接保留解析工作任务返回的只读文件描述符，后续规范内容扫描和内容
    寻址存储可以复用同一稳定读取合同，不需要把完整输出复制到内存。
    """

    @property
    def metadata(self) -> DocumentParseCandidateMetadataV1:
        """返回与本次来源、分类和解析环境绑定的有界诊断数据。"""

        ...


class DocumentParserOutputPort(StableObjectReaderPort, Protocol):
    """传输层已完整核对摘要的稳定只读文档解析输出。"""

    @property
    def digest(self) -> str:
        """返回父进程从实际描述符字节重算并核对的摘要。"""

        ...

    def close(self) -> None:
        """关闭传输层取得所有权的描述符。"""

        ...


@dataclass(frozen=True, slots=True)
class DoclingTaskExchangeV1:
    """已认证控制结果和可选的稳定解析输出。"""

    result: Mapping[str, object]
    output: DocumentParserOutputPort | None


class DoclingTaskTransportPort(Protocol):
    """一个实例只允许交付一次稳定文件描述符并接收一次结果。"""

    @property
    def action_code(self) -> DocumentParserActionV1:
        """返回创建任务时已经固定的动作。"""

        ...

    def exchange(
        self,
        *,
        reader: StableObjectReaderPort,
        arguments: Mapping[str, object],
        expect_output: bool,
    ) -> DoclingTaskExchangeV1:
        """发送无路径控制帧和恰好一个输入 FD。

        参数:
            reader（StableObjectReaderPort）表示保持稳定文件身份的有界只读流。
            arguments（Mapping[str, object]）表示已经按固定命令合同整理的启动参数。
            expect_output（bool）表示命令成功时是否必须产生非空标准输出。

        返回:
            DoclingTaskExchangeV1: 返回一次完整本机请求响应交换的已验证响应。
        """

        ...


class DoclingTaskBrokerPort(Protocol):
    """按解析动作打开一个已由唯一宿主 broker 就绪的 Docling FD 传输。"""

    def open_transport(
        self,
        *,
        action: DocumentParserActionV1,
    ) -> AbstractContextManager[DoclingTaskTransportPort]:
        """同一上下文只允许一次 exchange，退出即等待并清理工作任务。

        参数:
            action（DocumentParserActionV1）表示本次状态变更要求执行的受控动作。

        返回:
            AbstractContextManager[DoclingTaskTransportPort]: 返回一次请求独占、退出时关闭的本机传输通道。
        """

        ...


class MalwareScannerPort(Protocol):
    """对一个稳定只读文件描述符执行一次完整恶意内容扫描。"""

    def scan(
        self,
        *,
        reader: StableObjectReaderPort,
        expected_digest: str,
        stage: MalwareScanStageV1,
    ) -> MalwareScanResultV1:
        """只在完整输入被判定为干净且身份一致时返回。

        参数:
            reader（StableObjectReaderPort）表示保持稳定文件身份的有界只读流。
            expected_digest（str）表示 ``expected_digest`` 对应制品或记录的预期 SHA-256 摘要。
            stage（MalwareScanStageV1）表示状态机当前或目标处理阶段。

        返回:
            MalwareScanResultV1: 返回恶意内容扫描器对完整输入给出的稳定判定。
        """

        ...


class MalwareScanTaskPort(Protocol):
    """通过宿主直接 ClamAV 驱动打开一次扫描，不复用文档解析数据面。"""

    def open_scanner(
        self,
        *,
        item: ImportObjectV1,
        stage: MalwareScanStageV1,
    ) -> AbstractContextManager[MalwareScannerPort]:
        """返回只绑定该资料与扫描阶段的一次性扫描器。

        参数:
            item（ImportObjectV1）表示当前正在校验或规范化的单个集合元素。
            stage（MalwareScanStageV1）表示状态机当前或目标处理阶段。

        返回:
            AbstractContextManager[MalwareScannerPort]: 返回仅服务当前材料、退出时关闭的恶意内容扫描会话。
        """

        ...


class MalwareScanTimeObservationDescriptorPort(Protocol):
    """保存一次数据库时间查询形成的只读四 seal 匿名描述符。"""

    @property
    def descriptor(self) -> int:
        """返回只供宿主内容任务 broker 经 SCM_RIGHTS 读取的描述符。"""

        ...

    def verify_unchanged(self) -> None:
        """重新核对描述符 inode、规范字节与四项 seal 均未变化。"""

        ...


class MalwareScanTimeObservationProviderPort(Protocol):
    """用一次 PostgreSQL 查询产生与当前扫描身份绑定的时间观察。"""

    def open_observation(
        self,
        *,
        operation_ref: str,
        scan_ref: str,
        sequence: int,
    ) -> AbstractContextManager[MalwareScanTimeObservationDescriptorPort]:
        """返回一次使用的 sealed memfd；不接受调用方时间或任意证据字段。

        参数:
            operation_ref（str）表示本次资料包处理操作的 UUIDv7。
            scan_ref（str）表示本次恶意内容扫描动作的 UUIDv7。
            sequence（int）表示用于拒绝重放或乱序结果的单调序号。

        返回:
            AbstractContextManager[MalwareScanTimeObservationDescriptorPort]:
                返回绑定当前工作者身份的权威观测只读上下文。
        """

        ...


class DocumentParserPort(Protocol):
    """在无网络的一次性工作任务中解析已通过分类的来源文件。"""

    def open_candidate(
        self,
        *,
        reader: StableObjectReaderPort,
        item: ImportObjectV1,
        detected_format: DetectedDocumentFormatBindingV1,
    ) -> AbstractContextManager[DocumentParseCandidatePort]:
        """打开流式候选；正式文档解析结果只能由后续独立验证形成。

        参数:
            reader（StableObjectReaderPort）表示保持稳定文件身份的有界只读流。
            item（ImportObjectV1）表示当前正在校验或规范化的单个集合元素。
            detected_format（DetectedDocumentFormatBindingV1）表示经内容探测确认、不得由文件名覆盖的材料格式。

        返回:
            AbstractContextManager[DocumentParseCandidatePort]: 返回尚未发布且可完成完整性验证的候选写入上下文。
        """

        ...
