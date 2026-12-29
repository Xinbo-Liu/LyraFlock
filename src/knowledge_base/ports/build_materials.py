"""向量索引构建读取规范正文和生成证据单元的窄端口。"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import AbstractAsyncContextManager, AbstractContextManager
from typing import Protocol

from knowledge_base.domain.build.build_attempts import BuildAttemptClaimV1
from knowledge_base.domain.build.build_execution import (
    BuildEvidenceContentCreateRequestV1,
    BuildEvidenceUnitDraftV1,
    BuildNonRetrievableSegmentV1,
    EvidenceContentWriteResultV1,
)
from knowledge_base.domain.build.build_input import (
    BuildInputBindingV1,
    BuildInputMaterialV1,
)
from knowledge_base.domain.build.vector_build import AbsoluteBuildDeadlineV1
from knowledge_base.ports.imports import StableObjectReaderPort

__all__ = [
    "BuildMaterialContentHandlePort",
    "BuildMaterialContentReaderPort",
    "DeterministicEvidenceUnitBuilderPort",
    "EvidenceContentCasPort",
    "EvidenceContentReadbackHandlePort",
]


class BuildMaterialContentHandlePort(StableObjectReaderPort, Protocol):
    """已经按材料引用打开并核对身份的规范正文稳定句柄。"""

    @property
    def material_ref(self) -> str:
        """返回本句柄服务的材料引用。"""

        ...

    @property
    def canonical_document_ref(self) -> str:
        """返回目录固定的规范文档引用。"""

        ...

    @property
    def content_object_ref(self) -> str:
        """返回目录固定的正文对象引用。"""

        ...

    @property
    def canonical_document_digest(self) -> bytes:
        """返回规范文档对象身份摘要，不把它冒充正文对象字节摘要。"""

        ...

    def iter_range_chunks(
        self,
        *,
        start_byte: int,
        end_byte_exclusive: int,
        chunk_size: int = 65_536,
    ) -> Iterator[bytes]:
        """按稳定句柄读取一个半开字节区间，不改变共享文件偏移。

        参数:
            start_byte（int）表示流式读取区间的起始字节偏移。
            end_byte_exclusive（int）表示读取区间不包含的末端字节偏移。
            chunk_size（int）表示单次流式读取允许占用的最大字节数。

        返回:
            Iterator[bytes]: 按请求区间顺序产出有界字节块，且不越过稳定文件句柄。
        """

        ...


class BuildMaterialContentReaderPort(Protocol):
    """只按固定目录材料打开规范正文，不接受宿主路径或调用方文件名。"""

    def open_content(
        self,
        *,
        material: BuildInputMaterialV1,
    ) -> AbstractContextManager[BuildMaterialContentHandlePort]:
        """返回稳定句柄；退出上下文前必须能够再次核对未发生变化。

        参数:
            material（BuildInputMaterialV1）表示当前导入包中经目录边界确认的单份材料。

        返回:
            AbstractContextManager[BuildMaterialContentHandlePort]: 返回绑定稳定文件身份且离开上下文即关闭的只读内容流。
        """

        ...


class EvidenceContentReadbackHandlePort(StableObjectReaderPort, Protocol):
    """create-if-absent 后按对象引用重新打开的稳定证据正文句柄。"""

    @property
    def content_object_ref(self) -> str:
        """返回本句柄实际打开的内容寻址对象引用。"""

        ...

    @property
    def content_digest(self) -> bytes:
        """返回打开时从对象身份取得、仍须对完整字节重算的摘要。"""

        ...


class EvidenceContentCasPort(Protocol):
    """供应商中立的证据正文 create-if-absent 写入和权威回读边界。"""

    async def stage_sealed_content(
        self, *, attempt_ref: str, content_digest: str, size_bytes: int, deadline: AbsoluteBuildDeadlineV1,
    ) -> None:
        """将已采用证据包的原 CAS 对象核对后复制到当前候选。"""
        ...

    async def stage_material(
        self, *, attempt_ref: str, material: BuildInputMaterialV1,
        content: BuildMaterialContentHandlePort, deadline: AbsoluteBuildDeadlineV1,
    ) -> None:
        """把同一稳定原材料复制至已登记尝试树，供控制面独立核验完整覆盖。

        参数:
            attempt_ref（str）表示当前已领取并绑定的构建尝试。
            material（BuildInputMaterialV1）表示目录给出的完整规范对象身份。
            content（BuildMaterialContentHandlePort）表示仍打开的原 CAS 只读句柄。
            deadline（AbsoluteBuildDeadlineV1）表示本次构建原绝对截止。
        """

        ...

    async def create_if_absent(
        self,
        *,
        request: BuildEvidenceContentCreateRequestV1,
        content_chunks: AsyncIterator[bytes],
    ) -> EvidenceContentWriteResultV1:
        """流式创建或核对同摘要对象；内容冲突和结果未知必须失败关闭。

        参数:
            request（BuildEvidenceContentCreateRequestV1）表示已经形成身份、范围与期限约束的调用请求。
            content_chunks（AsyncIterator[bytes]）表示保持原顺序、供流式写入的正文数据块。

        返回:
            EvidenceContentWriteResultV1: 返回新建或已存在不可变对象的统一身份与大小证明。
        """

        ...

    def open_readback(
        self,
        *,
        request: BuildEvidenceContentCreateRequestV1,
        write_result: EvidenceContentWriteResultV1,
    ) -> AbstractAsyncContextManager[EvidenceContentReadbackHandlePort]:
        """在同一截止内独立重开刚创建的对象，供应用重算完整摘要和长度。

        参数:
            request（BuildEvidenceContentCreateRequestV1）表示已经形成身份、范围与期限约束的调用请求。
            write_result（EvidenceContentWriteResultV1）表示不可变对象写入完成后返回的身份与大小证明。

        返回:
            AbstractAsyncContextManager[EvidenceContentReadbackHandlePort]:
                返回用于核对不可变对象内容与摘要的只读上下文。
        """

        ...


class DeterministicEvidenceUnitBuilderPort(Protocol):
    """按冻结的正文或表格规则，流式生成一个材料的确定性证据单元。

    实现必须把 ``claim`` 的空间、任务、工作器和知识版本，以及 ``binding``
    中的资料快照和构建输入摘要纳入每个返回单元的身份字段，并给出材料内连续
    序号、结构父定位和规范正文字节范围。必需关联摘要及内容对象引用由应用层
    权威派生，不能由本端口自由提供。调用方必须在打开和读取正文前拒绝超过
    8 MiB 的单项材料；实现也须在分配完整文本或调用 tokenizer 前重复核验。
    表格按完整行组组织；超长行组建立需回读原结构的定位片段，规范单元格保持完整。
    """

    def iter_units(
        self,
        *,
        claim: BuildAttemptClaimV1,
        binding: BuildInputBindingV1,
        material: BuildInputMaterialV1,
        content: BuildMaterialContentHandlePort,
    ) -> AsyncIterator[BuildEvidenceUnitDraftV1 | BuildNonRetrievableSegmentV1]:
        """保持稳定正文句柄打开，异步逐个返回并为任务心跳主动让出。

        参数:
            claim（BuildAttemptClaimV1）表示当前工作者持有且仍需验证有效期的排他认领。
            binding（BuildInputBindingV1）表示经上游校验、待用于建立运行隔离关系的绑定记录。
            material（BuildInputMaterialV1）表示当前导入包中经目录边界确认的单份材料。
            content（BuildMaterialContentHandlePort）表示待写入、解析或分块的规范正文内容。

        返回:
            AsyncIterator[BuildEvidenceUnitDraftV1 | BuildNonRetrievableSegmentV1]: 按材料规范顺序产出解析后的内容单元。
        """

        ...
