"""资料导入应用需要的不可变文件、处理工作器与最终目录端口。"""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal, Protocol

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.domain.build.cas_publication import CasPublicationObjectV1
from knowledge_base.domain.import_processing.diagnostics import ImportDiagnosticV1
from knowledge_base.domain.import_processing.imports import ImmutableImportPackageV1, ImportObjectV1

__all__ = [
    "CanonicalParseResultV1",
    "ContentAddressedWriteResultV1",
    "ImportCatalogPort",
    "ImportCatalogRejected",
    "ImportCleanupRequiresAttention",
    "ImportPublicationWait",
    "ImportClaimProcessorFactoryPort",
    "ImportClaimProcessorPort",
    "ImportInboxPort",
    "ImportClaimWindowAuthorityPort",
    "ImportPackageHandlePort",
    "ImportProcessingClaimV1",
    "ImportProcessingClaimLostError",
    "ImportProcessingClaimWindowV1",
    "ImportProcessingSessionPort",
    "ImportProcessingStageV1",
    "ImportTerminalStateV1",
    "ParsedMaterialV1",
    "StableObjectReaderPort",
    "StableStoredContentPort",
]


class StableObjectReaderPort(Protocol):
    """一个从打开到处理结束均保持身份不变的只读普通文件。"""

    @property
    def descriptor(self) -> int:
        """返回供本机偏移读取及固定工作器经 SCM_RIGHTS 交接使用的只读文件描述符。"""

        ...

    @property
    def size_bytes(self) -> int:
        """返回打开时核对的精确字节数。"""

        ...

    def iter_chunks(self, *, chunk_size: int = 1_048_576) -> Iterator[bytes]:
        """从稳定句柄按偏移流式读取，不改变共享文件偏移。

        参数:
            chunk_size（int）表示单次流式读取允许占用的最大字节数。

        返回:
            Iterator[bytes]: 按原始内容顺序产出有界字节块，避免整包载入内存。
        """

        ...

    def verify_unchanged(self) -> None:
        """重新读取句柄身份并要求与打开时逐项相同。"""

        ...


class StableStoredContentPort(Protocol):
    """解析工作目录内可重复打开、且摘要和大小已经固定的内容对象。"""

    @property
    def digest(self) -> str:
        """返回对完整对象字节计算的规范 SHA-256 文本。"""

        ...

    @property
    def size_bytes(self) -> int:
        """返回后续每次打开都必须匹配的精确字节数。"""

        ...

    def open_reader(self) -> AbstractContextManager[StableObjectReaderPort]:
        """打开一个本次上下文独占的稳定只读句柄。

        返回:
            AbstractContextManager[StableObjectReaderPort]: 返回在上下文退出时关闭的稳定导入包读取器。
        """

        ...


class ImportPackageHandlePort(Protocol):
    """已绑定 manifest 和精确包目录身份的只读处理句柄。"""

    @property
    def package(self) -> ImmutableImportPackageV1:
        """返回经规范字节、权利依据、权利声明、来源关系和 ACL 引用验证的包。"""

        ...

    def open_object(self, item: ImportObjectV1) -> AbstractContextManager[StableObjectReaderPort]:
        """逐级相对打开清单对象并验证单链接普通文件身份。

        参数:
            item（ImportObjectV1）表示当前正在校验或规范化的单个集合元素。

        返回:
            AbstractContextManager[StableObjectReaderPort]: 返回绑定摘要身份且退出上下文即关闭的只读对象流。
        """

        ...

    def verify_tree_unchanged(self) -> None:
        """完成处理前重新核对包根、目录清单和路径集合。"""

        ...


class ImportInboxPort(Protocol):
    """从固定导入箱按数据库已提交的 operation_ref 唯一发现包。"""

    def open_unique_package(
        self,
        *,
        space_ref: str,
        manifest_digest: str,
    ) -> AbstractContextManager[ImportPackageHandlePort]:
        """拒绝零个、多个或身份不一致的候选目录。

        参数:
            space_ref（str）表示接收该资料包的知识空间 UUIDv7。
            manifest_digest（str）表示 ``manifest_digest`` 对应制品或记录的预期 SHA-256 摘要。

        返回:
            AbstractContextManager[ImportPackageHandlePort]: 返回排他打开、可检测读中变化的导入包上下文。
        """

        ...


class ImportProcessingStageV1(StrEnum):
    """数据库包行允许的五个顺序阶段文本。"""

    IDENTITY_CHECK = "identity_check"
    MALWARE_SCAN = "malware_scan"
    PARSE = "parse"
    CONTENT_SCAN = "content_scan"
    CATALOG_COMMIT = "catalog_commit"


class ImportTerminalStateV1(StrEnum):
    """资料处理失败时数据库接受的固定结束状态文本。"""

    REJECTED = "rejected"
    FAILED_RETRYABLE = "failed_retryable"
    FAILED_TERMINAL = "failed_terminal"
    CANCELED = "canceled"


@dataclass(frozen=True, slots=True)
class ImportProcessingClaimV1:
    """数据库领取或推进后返回的单行比较并交换身份。"""

    space_ref: str
    import_package_ref: str
    processing_stage: str
    processing_revision: int
    processing_claim_ref: str
    processing_claim_expires_at: datetime
    processing_operation_ref: str


class ImportCatalogRejected(RuntimeError):
    """目录根据原件、当前权限及解析覆盖拒绝本次替换，原因可随操作回读。"""


type ImportPublicationWait = Literal["waiting_cleanup", "cleanup_requires_attention"]


class ImportCleanupRequiresAttention(RuntimeError):
    """同一内容的清理需要对账，应释放当前解析名额，保留原包供重试。"""


class ImportProcessingClaimLostError(RuntimeError):
    """处理修订号、占用引用或截止时间不再匹配数据库当前行。"""


@dataclass(frozen=True, slots=True)
class ImportProcessingClaimWindowV1:
    """数据库生成的资料包独占处理引用及其 UTC 截止时间。"""

    claim_ref: str
    claim_expires_at: datetime

    def __post_init__(self) -> None:
        """在任务目录创建前拒绝非 UUIDv7 或非 UTC 截止时间。"""

        try:
            parsed = uuid.UUID(self.claim_ref)
        except (AttributeError, ValueError):
            raise KnowledgeContractError("资料处理占用引用必须为 UUIDv7") from None
        if parsed.version != 7 or parsed.variant != uuid.RFC_4122 or str(parsed) != self.claim_ref:
            raise KnowledgeContractError("资料处理占用引用必须为规范 UUIDv7")
        if (
            not isinstance(self.claim_expires_at, datetime)
            or self.claim_expires_at.tzinfo is None
            or self.claim_expires_at.utcoffset() != UTC.utcoffset(self.claim_expires_at)
        ):
            raise KnowledgeContractError("资料处理占用截止时间必须为 UTC")


class ImportClaimWindowAuthorityPort(Protocol):
    """用数据库时间生成或延长资料包的独占处理截止时间。"""

    async def issue(
        self,
        *,
        operation_ref: str,
        package_ref: str,
    ) -> ImportProcessingClaimWindowV1:
        """返回从未用于其他处理任务的引用与数据库 UTC 截止时间。

        参数:
            operation_ref（str）表示本次资料包处理操作的 UUIDv7。
            package_ref（str）表示已经登记且等待领取的不可变资料包 UUIDv7。

        返回:
            ImportProcessingClaimWindowV1: 返回数据库生成的新 UUIDv7 认领引用及其 UTC 截止时间。
        """

        ...

    async def renew(
        self,
        *,
        claim: ImportProcessingClaimV1,
    ) -> ImportProcessingClaimWindowV1:
        """保持独占处理引用不变，并返回新的数据库 UTC 截止时间。

        参数:
            claim（ImportProcessingClaimV1）表示当前工作者持有且仍需验证有效期的排他认领。

        返回:
            ImportProcessingClaimWindowV1: 返回保持原认领引用、仅延长数据库截止时间的窗口。
        """

        ...


class ImportProcessingSessionPort(Protocol):
    """串行使用最新处理修订号完成阶段变化或最终状态写入。"""

    @property
    def current_claim(self) -> ImportProcessingClaimV1:
        """返回最近一次数据库成功写入所对应的处理身份。"""

        ...

    async def advance(
        self,
        next_stage: ImportProcessingStageV1,
    ) -> ImportProcessingClaimV1:
        """续期后按数据库规定顺序进入下一阶段。

        参数:
            next_stage（ImportProcessingStageV1）表示状态机校验通过后要进入的固定后继阶段。

        返回:
            ImportProcessingClaimV1: 返回阶段、修订号与认领期限均已更新的权威处理身份。
        """

        ...

    async def fail(
        self,
        terminal_state: ImportTerminalStateV1,
        failure_codes: Sequence[str],
        *, diagnostics: Sequence[ImportDiagnosticV1] = (),
    ) -> None:
        """使用最新修订号写入固定失败状态。

        参数:
            terminal_state（ImportTerminalStateV1）表示任务完成后必须写入的允许终态。
            failure_codes（Sequence[str]）表示允许当前执行路径映射的封闭失败码集合。

        副作用:
            以最新修订号原子写入失败终态和固定错误码；认领已失效时不得覆盖数据库状态。
        """

        ...

    async def register_publication(self, *, objects: Sequence[CasPublicationObjectV1]) -> None:
        """在独立短事务确认整包发布保护；未知结果不得开始 CAS 写入。"""
        ...

    async def commit(
        self,
        *,
        manifest_digest_input_canonical_bytes: bytes,
        acl_policy_validation_bytes: Sequence[Mapping[str, object]],
        object_results: Sequence[Mapping[str, object]],
    ) -> Mapping[str, object]:
        """使用最新修订号提交全部已验证结果。

        参数:
            manifest_digest_input_canonical_bytes（bytes）表示计算清单摘要时唯一允许使用的规范字节。
            acl_policy_validation_bytes（Sequence[Mapping[str, object]]）表示按来源声明顺序排列的 ACL 策略核验参数对象。
            object_results（Sequence[Mapping[str, object]]）表示各对象处理完成后按输入顺序汇总的结果。

        返回:
            Mapping[str, object]: 返回数据库确认发布的包目录身份与对象数量。
        """

        ...


class ImportClaimProcessorPort(Protocol):
    """在一份独立任务目录中完成已领取包的固定处理阶段。"""

    async def process(
        self,
        *,
        package: ImportPackageHandlePort,
        session: ImportProcessingSessionPort,
    ) -> None:
        """形成数据库最终状态；任何未完成阶段均返回失败。

        参数:
            package（ImportPackageHandlePort）表示已经通过目录和文件身份检查的导入包。
            session（ImportProcessingSessionPort）表示串行持有最新数据库修订号的处理会话。

        副作用:
            依次执行五个处理阶段，并通过会话提交完整目录或写入受控失败终态。
        """

        ...


class ImportClaimProcessorFactoryPort(Protocol):
    """按资料包独占处理引用创建并清理一次独立处理环境。

    本工厂只组合稳定文件描述符、ClamAV、格式分类、Docling、规范正文检查和
    内容寻址存储，最终以同一资料包处理引用原子提交目录。证据单元分段、TEI 向量
    生成与 Qdrant 写入属于目录提交后的独立索引构建任务，不得在本工厂启动。
    """

    def open_unique_claim(
        self,
        *,
        operation_ref: str,
        package_ref: str,
        claim_ref: str,
    ) -> AbstractAsyncContextManager[ImportClaimProcessorPort]:
        """为本次领取创建不复用旧输出的资料包处理环境。

        该环境只推进资料包的五个处理阶段并提交目录；不得领取、推导或伪造
        build attempt、collection 或写凭据身份。

        参数:
            operation_ref（str）表示本次资料包处理操作的 UUIDv7。
            package_ref（str）表示本次操作唯一允许处理的不可变资料包 UUIDv7。
            claim_ref（str）表示数据库为本次排他领取签发的 UUIDv7。

        返回:
            AbstractAsyncContextManager[ImportClaimProcessorPort]: 返回当前操作唯一且带期限的排他认领上下文。
        """

        ...


@dataclass(frozen=True, slots=True)
class ContentAddressedWriteResultV1:
    """流式写入、同步并重新读取核对后的内容寻址结果。"""

    content_ref: str
    digest: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class ParsedMaterialV1:
    """经父进程复核的材料规范字节、摘要输入字节、稳定正文对象和内部标识别名。"""

    material_full_canonical_bytes: bytes
    material_digest_input_canonical_bytes: bytes
    canonical_content: StableStoredContentPort
    identifier_aliases: tuple[Mapping[str, object], ...]


@dataclass(frozen=True, slots=True)
class CanonicalParseResultV1:
    """父进程完成格式检测、解析和安全检查后的单对象目录提交结果。"""

    file_format_detection_result_full_canonical_bytes: bytes
    file_format_detection_result_digest_input_canonical_bytes: bytes
    document_parse_result_full_canonical_bytes: bytes
    document_parse_result_digest_input_canonical_bytes: bytes
    canonical_document_result_full_canonical_bytes: bytes
    canonical_document_result_digest_input_canonical_bytes: bytes
    canonical_text: StableStoredContentPort
    materials: tuple[ParsedMaterialV1, ...]


class ImportCatalogPort(Protocol):
    """只经 PostgreSQL 受控函数推进包行和提交最终目录。"""

    async def claim(
        self,
        *,
        package: ImmutableImportPackageV1,
        operation_ref: str,
        claim_ref: str,
        claim_expires_at: datetime,
    ) -> ImportProcessingClaimV1 | None:
        """先比较操作绑定摘要，再在宿主容量内原子领取指定包的处理租约。

        参数:
            package（ImmutableImportPackageV1）表示已经通过目录和文件身份检查的导入包。
            operation_ref（str）表示本次资料包处理操作的 UUIDv7。
            claim_ref（str）表示数据库为本次排他领取签发的 UUIDv7。
            claim_expires_at（datetime）表示数据库签发且晚于当前时刻的 UTC 认领截止时间。

        返回:
            ImportProcessingClaimV1 | None: 返回成功取得的带期限任务认领；无可用任务时返回空值。
        """

        ...

    async def heartbeat(
        self,
        *,
        claim: ImportProcessingClaimV1,
        claim_expires_at: datetime,
    ) -> ImportProcessingClaimV1:
        """按修订号与独占处理引用延长截止时间。

        参数:
            claim（ImportProcessingClaimV1）表示当前工作者持有且仍需验证有效期的排他认领。
            claim_expires_at（datetime）表示续期后必须写回数据库的 UTC 认领截止时间。

        返回:
            ImportProcessingClaimV1: 返回保持处理阶段和工作身份、仅更新期限与修订号的认领。
        """

        ...

    async def advance(
        self,
        *,
        claim: ImportProcessingClaimV1,
        next_stage: ImportProcessingStageV1,
        claim_expires_at: datetime,
    ) -> ImportProcessingClaimV1:
        """按固定顺序推进一个阶段。

        参数:
            claim（ImportProcessingClaimV1）表示当前工作者持有且仍需验证有效期的排他认领。
            next_stage（ImportProcessingStageV1）表示状态机校验通过后要进入的固定后继阶段。
            claim_expires_at（datetime）表示进入下一阶段时一并写入的 UTC 认领截止时间。

        返回:
            ImportProcessingClaimV1: 返回数据库确认下一阶段后的新修订号和认领期限。
        """

        ...

    async def fail(
        self,
        *,
        claim: ImportProcessingClaimV1,
        terminal_state: ImportTerminalStateV1,
        failure_codes: Sequence[str],
        diagnostics: Sequence[ImportDiagnosticV1] = (),
    ) -> None:
        """以类型化结束状态完成包处理，不写任何可读目录行。

        参数:
            claim（ImportProcessingClaimV1）表示当前工作者持有且仍需验证有效期的排他认领。
            terminal_state（ImportTerminalStateV1）表示任务完成后必须写入的允许终态。
            failure_codes（Sequence[str]）表示允许当前执行路径映射的封闭失败码集合。

        副作用:
            以当前认领和修订号原子结束资料包处理，不创建任何正式目录记录。
        """

        ...

    async def register_publication(
        self, *, claim: ImportProcessingClaimV1, objects: Sequence[CasPublicationObjectV1]
    ) -> ImportPublicationWait | None:
        """短事务返回清理等待原因，或以完整登记回执确认整包取得写入权。"""
        ...

    async def commit(
        self,
        *,
        claim: ImportProcessingClaimV1,
        manifest_digest_input_canonical_bytes: bytes,
        acl_policy_validation_bytes: Sequence[Mapping[str, object]],
        object_results: Sequence[Mapping[str, object]],
    ) -> Mapping[str, object]:
        """在单个事务中验证全部结果树并使整包目录可见。

        参数:
            claim（ImportProcessingClaimV1）表示当前工作者持有且仍需验证有效期的排他认领。
            manifest_digest_input_canonical_bytes（bytes）表示计算清单摘要时唯一允许使用的规范字节。
            acl_policy_validation_bytes（Sequence[Mapping[str, object]]）表示按来源声明顺序排列的 ACL 策略核验参数对象。
            object_results（Sequence[Mapping[str, object]]）表示各对象处理完成后按输入顺序汇总的结果。

        返回:
            Mapping[str, object]: 返回事务提交后正式可见的包目录身份与对象数量。
        """

        ...
