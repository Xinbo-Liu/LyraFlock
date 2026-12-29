"""文档向量与一次构建任务写入使用的中立值对象。"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Final

from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.primitives import require_uuidv7_v1 as _require_uuidv7
from knowledge_base.domain.foundation.canonical import require_sha256_v1
from knowledge_base.domain.foundation.collection_identity import credential_collection_ref, retrieval_collection_ref

__all__ = [
    "MAXIMUM_VECTOR_BATCH_ITEMS_V1",
    "AbsoluteBuildDeadlineV1",
    "BuildAttemptIdentityV1",
    "BuildVectorPointV1",
    "DenseVectorV1",
    "DocumentEmbeddingBatchV1",
    "DocumentEmbeddingInputV1",
    "DocumentEmbeddingResultV1",
    "VectorBuildIntegrityError",
    "VectorBuildResultUnknown",
    "VectorBuildUnavailable",
    "VectorBatchWriteResultV1",
    "VectorWriteBatchRequestV1",
]


MAXIMUM_VECTOR_BATCH_ITEMS_V1: Final[int] = 16
_MAXIMUM_EVIDENCE_TEXT_BYTES: Final[int] = 262_144
_L2_SQUARED_FLOAT32_ERROR_BOUND: Final[float] = 2.0**-12


class VectorBuildUnavailable(RuntimeError):
    """向量服务、任务状态或固定运行条件使本次构建不能继续。"""


class VectorBuildIntegrityError(RuntimeError):
    """向量或已写记录与本次构建固定身份不一致。"""


class VectorBuildResultUnknown(RuntimeError):
    """Qdrant 写入结果经过限定读取和核对后仍无法确定。"""


def _require_utc(value: object, *, field_name: str) -> datetime:
    """要求零偏移且带时区的时间，并转换为 UTC；保留原微秒精度。"""

    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise KnowledgeContractError(f"{field_name} 必须为 UTC 时间")
    return value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class AbsoluteBuildDeadlineV1:
    """调用方以单调时钟确定的一次完整调用截止点。"""

    monotonic_deadline_ns: int

    def __post_init__(self) -> None:
        """拒绝布尔伪整数、零值和负值。"""

        if type(self.monotonic_deadline_ns) is not int or self.monotonic_deadline_ns <= 0:
            raise KnowledgeContractError("向量构建单调截止必须为正整数纳秒")

    def remaining_seconds(self, *, monotonic_now_ns: int) -> float:
        """按同一单调时钟返回剩余秒数，过期时明确失败。

        参数:
            monotonic_now_ns（int）表示调用时读取的单调时钟纳秒值，用于期限判断。

        返回:
            float: 当前单调时刻到本次调用截止点的正剩余秒数，不包含任务画像预算。
        """

        if type(monotonic_now_ns) is not int or monotonic_now_ns < 0:
            raise KnowledgeContractError("当前单调时间必须为非负整数纳秒")
        remaining_ns = self.monotonic_deadline_ns - monotonic_now_ns
        if remaining_ns <= 0:
            raise VectorBuildUnavailable("vector_build_deadline_exceeded")
        return remaining_ns / 1_000_000_000


@dataclass(frozen=True, slots=True)
class DocumentEmbeddingInputV1:
    """待原样提交的文档证据正文；本值对象不添加或识别查询指令前缀。"""

    evidence_unit_ref: str
    text: str
    dense_input_digest: str

    def __post_init__(self) -> None:
        """核对身份、正文 UTF-8 字节上限和原文摘要；HTTP 编码后的请求上限由客户端核对。"""

        _require_uuidv7(self.evidence_unit_ref, field_name="evidence_unit_ref")
        if not isinstance(self.text, str) or not self.text:
            raise KnowledgeContractError("文档向量输入不得为空")
        try:
            encoded = self.text.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            raise KnowledgeContractError("文档向量输入必须为有效 UTF-8 文本") from None
        if len(encoded) > _MAXIMUM_EVIDENCE_TEXT_BYTES:
            raise KnowledgeContractError("文档向量正文超过固定 UTF-8 字节上限")
        expected_digest = "sha256:" + sha256(encoded).hexdigest()
        if require_sha256_v1(self.dense_input_digest, field_name="dense_input_digest") != expected_digest:
            raise KnowledgeContractError("dense_input_digest 与无前缀文档正文不一致")


@dataclass(frozen=True, slots=True)
class DocumentEmbeddingBatchV1:
    """最多十六项、保持调用方稳定顺序的文档向量批次。"""

    items: tuple[DocumentEmbeddingInputV1, ...]
    deadline: AbsoluteBuildDeadlineV1

    def __post_init__(self) -> None:
        """拒绝空批、可变容器、重复身份和超过逻辑批上限。"""

        if type(self.items) is not tuple or not 1 <= len(self.items) <= MAXIMUM_VECTOR_BATCH_ITEMS_V1:
            raise KnowledgeContractError("文档向量逻辑批必须包含 1..16 项")
        if any(not isinstance(item, DocumentEmbeddingInputV1) for item in self.items):
            raise KnowledgeContractError("文档向量逻辑批包含非法项")
        refs = tuple(item.evidence_unit_ref for item in self.items)
        if len(set(refs)) != len(refs):
            raise KnowledgeContractError("文档向量逻辑批不得重复证据单元")
        if not isinstance(self.deadline, AbsoluteBuildDeadlineV1):
            raise KnowledgeContractError("文档向量逻辑批缺少绝对截止")


@dataclass(frozen=True, slots=True)
class DenseVectorV1:
    """经过维数、有限数和 L2 归一化重新核对的稠密向量。"""

    values: tuple[float, ...]
    dimension: int

    def __post_init__(self) -> None:
        """维度来自已核验的服务配置，禁止用返回长度反推或自动截断。"""
        if (type(self.dimension) is not int or not 1 <= self.dimension <= 4096
                or type(self.values) is not tuple or len(self.values) != self.dimension):
            raise KnowledgeContractError("稠密向量必须符合登记维度且为不可变 tuple")
        if any(type(value) is not float or not math.isfinite(value) for value in self.values):
            raise KnowledgeContractError("稠密向量只能包含有限 float")
        try:
            squared_norm = math.fsum(value * value for value in self.values)
        except OverflowError:
            raise KnowledgeContractError("稠密向量不是 L2 归一化结果") from None
        if abs(squared_norm - 1.0) > _L2_SQUARED_FLOAT32_ERROR_BOUND:
            raise KnowledgeContractError("稠密向量不是 L2 归一化结果")


@dataclass(frozen=True, slots=True)
class DocumentEmbeddingResultV1:
    """一个文档输入与其已核对稠密向量的稳定关联。"""

    evidence_unit_ref: str
    dense_input_digest: str
    vector: DenseVectorV1

    def __post_init__(self) -> None:
        """拒绝非法身份、摘要或未核对向量。"""

        _require_uuidv7(self.evidence_unit_ref, field_name="evidence_unit_ref")
        require_sha256_v1(self.dense_input_digest, field_name="dense_input_digest")
        if not isinstance(self.vector, DenseVectorV1):
            raise KnowledgeContractError("文档向量结果缺少已核对向量")


@dataclass(frozen=True, slots=True)
class BuildAttemptIdentityV1:
    """构建领取的身份快照；当前有效期与资源存续状态须由调用边界另行核对。"""

    space_ref: str
    attempt_ref: str
    collection_ref: str
    writer_credential_ref: str
    started_at: datetime
    credential_expires_at: datetime
    worker_start_ref: str
    state: str

    def __post_init__(self) -> None:
        """核对集合命名、领取状态以及由数据库时间推导的凭据截止。"""

        space_ref = _require_uuidv7(self.space_ref, field_name="space_ref")
        attempt_ref = _require_uuidv7(self.attempt_ref, field_name="attempt_ref")
        _require_uuidv7(self.writer_credential_ref, field_name="writer_credential_ref")
        _require_uuidv7(self.worker_start_ref, field_name="worker_start_ref")
        expected_collection = retrieval_collection_ref(space_ref, attempt_ref)
        if self.collection_ref != expected_collection:
            raise KnowledgeContractError("collection_ref 与空间和构建任务身份不一致")
        started_at = _require_utc(self.started_at, field_name="started_at")
        expires_at = _require_utc(self.credential_expires_at, field_name="credential_expires_at")
        if expires_at != started_at + timedelta(hours=24):
            raise KnowledgeContractError("credential_expires_at 必须等于 started_at + 24 小时")
        if self.state != "running":
            raise KnowledgeContractError("只有已领取且仍为 running 的构建任务可以写入")

    @property
    def credential_collection_ref(self) -> str:
        """返回本空间唯一的 Qdrant 凭据控制集合名称。

        返回:
            str: 返回由空间 UUID 派生的固定 Qdrant 凭据控制集合名。
        """

        return credential_collection_ref(self.space_ref)

    @property
    def execution_expires_at(self) -> datetime:
        """返回数据库开始时间推导的二十小时构建硬截止。

        返回:
            datetime: 返回数据库开始时刻之后二十小时的带时区硬截止。
        """

        return self.started_at + timedelta(hours=20)


@dataclass(frozen=True, slots=True)
class BuildVectorPointV1:
    """供应商中立的证据单元向量写入输入。"""

    evidence_unit_ref: str
    material_ref: str
    source_ref: str = field(kw_only=True)
    unit_identity_digest: str
    dense_vector: DenseVectorV1
    dense_input_digest: str
    lexical_text: str
    lexical_input_digest: str
    required_relations_digest: str

    def __post_init__(self) -> None:
        """验证身份与摘要格式，并重算词法原文摘要；关联内容的核验不在本值对象内执行。"""

        _require_uuidv7(self.evidence_unit_ref, field_name="evidence_unit_ref")
        _require_uuidv7(self.material_ref, field_name="material_ref")
        _require_uuidv7(self.source_ref, field_name="source_ref")
        require_sha256_v1(self.unit_identity_digest, field_name="unit_identity_digest")
        if not isinstance(self.dense_vector, DenseVectorV1):
            raise KnowledgeContractError("向量点缺少已核对稠密向量")
        require_sha256_v1(self.dense_input_digest, field_name="dense_input_digest")
        if not isinstance(self.lexical_text, str) or not self.lexical_text:
            raise KnowledgeContractError("向量点词法正文不得为空")
        try:
            lexical_bytes = self.lexical_text.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            raise KnowledgeContractError("向量点词法正文必须为有效 UTF-8") from None
        if len(lexical_bytes) > _MAXIMUM_EVIDENCE_TEXT_BYTES:
            raise KnowledgeContractError("向量点词法正文超过固定 UTF-8 字节上限")
        expected_lexical_digest = "sha256:" + sha256(lexical_bytes).hexdigest()
        if require_sha256_v1(self.lexical_input_digest, field_name="lexical_input_digest") != expected_lexical_digest:
            raise KnowledgeContractError("lexical_input_digest 与词法正文不一致")
        require_sha256_v1(self.required_relations_digest, field_name="required_relations_digest")


@dataclass(frozen=True, slots=True)
class VectorWriteBatchRequestV1:
    """一次构建任务内最多十六个稳定点的写入请求。"""

    attempt: BuildAttemptIdentityV1
    points: tuple[BuildVectorPointV1, ...]
    deadline: AbsoluteBuildDeadlineV1

    def __post_init__(self) -> None:
        """拒绝空批、重复或未按 UUID 字节升序排列的点。"""

        if not isinstance(self.attempt, BuildAttemptIdentityV1):
            raise KnowledgeContractError("向量写入请求缺少构建任务身份")
        if type(self.points) is not tuple or not 1 <= len(self.points) <= MAXIMUM_VECTOR_BATCH_ITEMS_V1:
            raise KnowledgeContractError("向量写入批次必须包含 1..16 个点")
        if any(not isinstance(point, BuildVectorPointV1) for point in self.points):
            raise KnowledgeContractError("向量写入批次包含非法点")
        point_refs = tuple(point.evidence_unit_ref for point in self.points)
        expected_order = tuple(sorted(point_refs, key=lambda value: uuid.UUID(value).bytes))
        if point_refs != expected_order or len(set(point_refs)) != len(point_refs):
            raise KnowledgeContractError("向量写入点必须按 UUID 字节严格升序且不重复")
        if not isinstance(self.deadline, AbsoluteBuildDeadlineV1):
            raise KnowledgeContractError("向量写入请求缺少绝对截止")


@dataclass(frozen=True, slots=True)
class VectorBatchWriteResultV1:
    """写适配器对一个固定批次给出的进程内结果。"""

    attempt_ref: str
    collection_ref: str
    point_refs: tuple[str, ...]
    collection_schema_digest: str
    batch_request_digest: str
    point_write_digests: tuple[str, ...]
    reconciliation_used: bool
    repaired_missing_count: int

    def __post_init__(self) -> None:
        """校验批次结果字段及补写计数；不生成正式检索清单或证明构建已经封存。"""

        _require_uuidv7(self.attempt_ref, field_name="attempt_ref")
        if not isinstance(self.collection_ref, str) or not self.collection_ref:
            raise KnowledgeContractError("向量批写入结果 collection_ref 不得为空")
        if type(self.point_refs) is not tuple or not self.point_refs:
            raise KnowledgeContractError("向量批写入结果必须列出本批稳定点")
        for point_ref in self.point_refs:
            _require_uuidv7(point_ref, field_name="point_ref")
        require_sha256_v1(self.collection_schema_digest, field_name="collection_schema_digest")
        require_sha256_v1(self.batch_request_digest, field_name="batch_request_digest")
        if type(self.point_write_digests) is not tuple or len(self.point_write_digests) != len(self.point_refs):
            raise KnowledgeContractError("向量批次必须保留同序的逐点写入摘要")
        for digest in self.point_write_digests:
            require_sha256_v1(digest, field_name="point_write_digest")
        if type(self.reconciliation_used) is not bool:
            raise KnowledgeContractError("reconciliation_used 必须为布尔值")
        if type(self.repaired_missing_count) is not int or not 0 <= self.repaired_missing_count <= len(self.point_refs):
            raise KnowledgeContractError("repaired_missing_count 超出本批点数")
        if not self.reconciliation_used and self.repaired_missing_count != 0:
            raise KnowledgeContractError("未重新读取并核对时不得声称补写缺失点")
