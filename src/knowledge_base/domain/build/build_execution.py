"""一次向量索引构建中间结果使用的供应商中立值对象。"""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
from uuid import UUID

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    require_scalar_unicode_v1,
)
from agent_contracts.knowledge.primitives import require_uuidv7_v1 as _require_uuidv7
from knowledge_base.domain.build.build_attempts import BuildAttemptClaimV1
from knowledge_base.domain.build.vector_build import AbsoluteBuildDeadlineV1
from knowledge_base.domain.execution.local_launcher import maximum_one_shot_task_input_size_v1
from knowledge_base.domain.foundation.canonical import require_sha256_v1
from knowledge_base.domain.governance.outbox import QdrantControlActionV1

__all__ = [
    "BuildEvidenceByteRangeV1",
    "BuildEvidenceContentCreateRequestV1",
    "EvidenceContentWriteResultV1",
    "BuildEvidenceTokenRangeV1",
    "BuildEvidenceUnitDraftV1",
    "BuildNonRetrievableSegmentV1",
    "non_retrievable_segments_bytes_v1",
    "read_non_retrievable_segments_v1",
    "require_build_degradation_transport_v1",
]


def require_build_degradation_transport_v1(
    *, claim: BuildAttemptClaimV1, segments: tuple[BuildNonRetrievableSegmentV1, ...],
) -> bytes:
    """成功撤权前验证完整声明能随原 writer-revoke 宿主一次性任务输入 JSON 传输，超限不得进入未知领取。

    参数:
        claim（BuildAttemptClaimV1）表示已经真实领取的原构建身份。
        segments（tuple[BuildNonRetrievableSegmentV1, ...]）表示全部非截断降级声明。

    返回:
        bytes: 原声明的规范字节；包含声明的完整宿主一次性任务输入 JSON 已按 1 MiB 上限核验。
    """
    raw = non_retrievable_segments_bytes_v1(segments)
    payload = {
        "action_code": QdrantControlActionV1.WRITER_CREDENTIAL_REVOKE.value, "attempt_ref": claim.identity.attempt_ref,
        "collection_ref": claim.identity.collection_ref, "writer_credential_ref": claim.identity.writer_credential_ref,
        "target_ref": claim.identity.writer_credential_ref, "terminal_reason_code": "successful_index_finalization",
        "non_retrievable_segments_canonical_bytes_hex": raw.hex(),
    }
    if maximum_one_shot_task_input_size_v1(task_code="kb-qdrant-control-once", task_input=payload) > 1_048_576:
        raise KnowledgeContractError("build_degradation_task_input_limit_exceeded")
    return raw

_MAXIMUM_EVIDENCE_TEXT_BYTES = 262_144
_MAXIMUM_EVIDENCE_TOKENS = 512
_MAXIMUM_SIGNED_64BIT = (1 << 63) - 1


@dataclass(frozen=True, slots=True)
class BuildEvidenceByteRangeV1:
    """一个证据单元在材料规范 UTF-8 正文中的半开字节区间。"""

    start_byte: int
    end_byte_exclusive: int

    def __post_init__(self) -> None:
        """拒绝负数、空区间和 64 位有符号整数 无法保存的边界。"""

        if type(self.start_byte) is not int or not 0 <= self.start_byte <= _MAXIMUM_SIGNED_64BIT:
            raise KnowledgeContractError("start_byte 必须为非负 64 位有符号整数")
        if (
            type(self.end_byte_exclusive) is not int
            or not self.start_byte < self.end_byte_exclusive <= _MAXIMUM_SIGNED_64BIT
        ):
            raise KnowledgeContractError("end_byte_exclusive 必须为大于起点的 64 位有符号整数")


@dataclass(frozen=True, slots=True)
class BuildEvidenceTokenRangeV1:
    """一个证据单元在冻结分词结果中的半开令牌区间。"""

    start_token: int
    end_token_exclusive: int

    def __post_init__(self) -> None:
        """拒绝负数、空区间和 64 位有符号整数 无法保存的边界。"""

        if type(self.start_token) is not int or not 0 <= self.start_token <= _MAXIMUM_SIGNED_64BIT:
            raise KnowledgeContractError("start_token 必须为非负 64 位有符号整数")
        if (
            type(self.end_token_exclusive) is not int
            or not self.start_token < self.end_token_exclusive <= _MAXIMUM_SIGNED_64BIT
        ):
            raise KnowledgeContractError("end_token_exclusive 必须为大于起点的 64 位有符号整数")


@dataclass(frozen=True, slots=True)
class BuildNonRetrievableSegmentV1:
    """同尝试完整超长结构的位置记录；不写 Qdrant，也不改写已接受解析结果。"""

    material_ref: str
    stable_locator_ref: str
    content_byte_range: BuildEvidenceByteRangeV1
    token_count: int
    reason_code: str = "complete_structure_exceeds_512_tokens"

    def __post_init__(self) -> None:
        """拒绝未知降级原因、伪超限或没有完整原字节位置的记录。"""
        _require_uuidv7(self.material_ref, field_name="material_ref")
        _require_text(self.stable_locator_ref, field_name="stable_locator_ref")
        if (
            type(self.content_byte_range) is not BuildEvidenceByteRangeV1
            or type(self.token_count) is not int or not 512 < self.token_count <= _MAXIMUM_SIGNED_64BIT
            or self.reason_code != "complete_structure_exceeds_512_tokens"
        ):
            raise KnowledgeContractError("build_non_retrievable_segment_invalid")

    def to_object(self) -> dict[str, object]:
        """形成随原成功撤权请求保存、最终由控制面复算的固定记录。

        返回:
            dict[str, object]: 完整原材料、定位、字节区间、实测令牌数和唯一超限原因。
        """
        return {"material_ref": self.material_ref, "stable_locator_ref": self.stable_locator_ref,
                "content_byte_range": {"start_byte": self.content_byte_range.start_byte,
                                       "end_byte_exclusive": self.content_byte_range.end_byte_exclusive},
                "token_count": self.token_count, "reason_code": self.reason_code}


def non_retrievable_segments_bytes_v1(segments: tuple[BuildNonRetrievableSegmentV1, ...]) -> bytes:
    """按材料 UUID 与完整字节起点固定排序编码全部超长结构，拒绝重复和重叠。

    参数:
        segments（tuple[BuildNonRetrievableSegmentV1, ...]）表示本尝试按输入顺序产生的完整降级清单。

    返回:
        bytes: 包含固定版本和 segments 数组的 RFC 8785 字节。
    """
    if type(segments) is not tuple:
        raise KnowledgeContractError("build_non_retrievable_segments_invalid")
    previous: tuple[bytes, int] | None = None
    for segment in segments:
        if type(segment) is not BuildNonRetrievableSegmentV1:
            raise KnowledgeContractError("build_non_retrievable_segments_invalid")
        material = UUID(segment.material_ref).bytes
        if previous is not None and (
            material < previous[0]
            or material == previous[0] and segment.content_byte_range.start_byte < previous[1]
        ):
            raise KnowledgeContractError("build_non_retrievable_segments_order_invalid")
        previous = material, segment.content_byte_range.end_byte_exclusive
    return canonical_json_bytes_v1({"schema_version": 1, "segments": [item.to_object() for item in segments]})


def read_non_retrievable_segments_v1(raw: bytes) -> tuple[BuildNonRetrievableSegmentV1, ...]:
    """读取原撤权载荷的规范降级清单，不把缺字段或非规范旧载荷默认为空。

    参数:
        raw（bytes）表示控制存储中原成功撤权请求保存的规范字节。

    返回:
        tuple[BuildNonRetrievableSegmentV1, ...]: 字段、顺序及完整区间均验证通过的原声明。
    """
    value = decode_canonical_json_object_v1(raw, field_name="non_retrievable_segments")
    items = value.get("segments")
    if set(value) != {"schema_version", "segments"} or type(value.get("schema_version")) is not int \
            or value["schema_version"] != 1 or not isinstance(items, list):
        raise KnowledgeContractError("build_non_retrievable_segments_invalid")
    result: list[BuildNonRetrievableSegmentV1] = []
    for item in items:
        if not isinstance(item, dict) or set(item) != {
            "material_ref", "stable_locator_ref", "content_byte_range", "token_count", "reason_code",
        }:
            raise KnowledgeContractError("build_non_retrievable_segment_fields_invalid")
        span = item["content_byte_range"]
        if not isinstance(span, dict) or set(span) != {"start_byte", "end_byte_exclusive"}:
            raise KnowledgeContractError("build_non_retrievable_segment_range_invalid")
        start, end, count = span["start_byte"], span["end_byte_exclusive"], item["token_count"]
        material, locator, reason = item["material_ref"], item["stable_locator_ref"], item["reason_code"]
        if (type(start) is not int or type(end) is not int or type(count) is not int
                or not isinstance(material, str) or not isinstance(locator, str) or not isinstance(reason, str)):
            raise KnowledgeContractError("build_non_retrievable_segment_value_invalid")
        result.append(BuildNonRetrievableSegmentV1(
            material, locator, BuildEvidenceByteRangeV1(start, end), count, reason,
        ))
    segments = tuple(result)
    if non_retrievable_segments_bytes_v1(segments) != raw:
        raise KnowledgeContractError("build_non_retrievable_segments_noncanonical")
    return segments


@dataclass(frozen=True, slots=True)
class BuildEvidenceUnitDraftV1:
    """固定材料分段实现产生、尚未写入目录和向量库的一个证据单元。

    构建身份字段让应用层能够拒绝把旧任务、旧资料快照或另一构建配置产生的
    分段结果混入当前任务。具体正文和表格分段算法仍由冻结实现负责，本对象不
    猜测边界或表格行列规则。
    """

    evidence_unit_ref: str
    parent_unit_ref: str | None
    space_ref: str
    material_ref: str
    source_ref: str = field(kw_only=True)
    knowledge_version_ref: str
    attempt_ref: str
    worker_start_ref: str
    source_snapshot_ref: str
    build_input_digest: bytes
    unit_ordinal: int
    unit_kind: str
    stable_locator_ref: str
    parent_stable_locator_ref: str
    token_range: BuildEvidenceTokenRangeV1
    content_byte_range: BuildEvidenceByteRangeV1
    text: str
    content_digest: bytes
    token_count: int
    retrieval_text: str | None = None

    def __post_init__(self) -> None:
        """拒绝可变身份、正文摘要与登记值不一致和无法进入固定向量协议的载荷。"""

        for field_name in (
            "evidence_unit_ref",
            "space_ref",
            "material_ref",
            "source_ref",
            "knowledge_version_ref",
            "attempt_ref",
            "worker_start_ref",
        ):
            _require_uuidv7(getattr(self, field_name), field_name=field_name)
        if self.parent_unit_ref is not None:
            _require_uuidv7(self.parent_unit_ref, field_name="parent_unit_ref")
            if self.parent_unit_ref == self.evidence_unit_ref:
                raise KnowledgeContractError("证据单元不得把自身声明为父单元")
        require_sha256_v1(self.source_snapshot_ref, field_name="source_snapshot_ref")
        if not isinstance(self.build_input_digest, bytes) or len(self.build_input_digest) != 32:
            raise KnowledgeContractError("build_input_digest 必须为 32 字节摘要")
        if type(self.unit_ordinal) is not int or not 0 <= self.unit_ordinal <= _MAXIMUM_SIGNED_64BIT:
            raise KnowledgeContractError("unit_ordinal 必须为非负 64 位有符号整数")
        for field_name in ("unit_kind", "stable_locator_ref", "parent_stable_locator_ref"):
            _require_text(getattr(self, field_name), field_name=field_name)
        if self.stable_locator_ref == self.parent_stable_locator_ref:
            raise KnowledgeContractError("证据定位不得与父定位相同")
        if not isinstance(self.token_range, BuildEvidenceTokenRangeV1):
            raise KnowledgeContractError("token_range 必须为具名半开令牌区间")
        if not isinstance(self.content_byte_range, BuildEvidenceByteRangeV1):
            raise KnowledgeContractError("content_byte_range 必须为具名半开字节区间")
        text = _require_text(self.text, field_name="text")
        encoded = text.encode("utf-8", errors="strict")
        if len(encoded) > _MAXIMUM_EVIDENCE_TEXT_BYTES:
            raise KnowledgeContractError("证据单元正文超过固定 UTF-8 字节上限")
        if not isinstance(self.content_digest, bytes) or self.content_digest != sha256(encoded).digest():
            raise KnowledgeContractError("content_digest 与证据单元完整正文不一致")
        if type(self.token_count) is not int or not 1 <= self.token_count <= _MAXIMUM_EVIDENCE_TOKENS:
            raise KnowledgeContractError("token_count 必须位于固定的 1..512")
        if self.token_range.end_token_exclusive - self.token_range.start_token != self.token_count:
            raise KnowledgeContractError("token_count 必须等于 token_range 半开区间长度")
        if self.unit_kind == "table_fragment":
            _require_text(self.retrieval_text, field_name="retrieval_text")
        elif self.retrieval_text is not None:
            raise KnowledgeContractError("完整证据的检索投影由原正文确定")


@dataclass(frozen=True, slots=True)
class BuildEvidenceContentCreateRequestV1:
    """一次证据正文 create-if-absent 写入及权威回读共享的完整身份。"""

    space_ref: str
    knowledge_version_ref: str
    attempt_ref: str
    worker_start_ref: str
    source_snapshot_ref: str
    build_input_digest: bytes
    material_ref: str
    evidence_unit_ref: str
    content_object_ref: str
    content_digest: bytes
    size_bytes: int
    deadline: AbsoluteBuildDeadlineV1

    def __post_init__(self) -> None:
        """绑定同一构建任务并要求对象引用完全由正文摘要派生。"""

        for field_name in (
            "space_ref",
            "knowledge_version_ref",
            "attempt_ref",
            "worker_start_ref",
            "material_ref",
            "evidence_unit_ref",
        ):
            _require_uuidv7(getattr(self, field_name), field_name=field_name)
        require_sha256_v1(self.source_snapshot_ref, field_name="source_snapshot_ref")
        _require_bytes32(self.build_input_digest, field_name="build_input_digest")
        digest = _require_bytes32(self.content_digest, field_name="content_digest")
        expected_ref = "sha256:" + digest.hex()
        if require_sha256_v1(self.content_object_ref, field_name="content_object_ref") != expected_ref:
            raise KnowledgeContractError("content_object_ref 必须由证据正文摘要唯一派生")
        if type(self.size_bytes) is not int or not 1 <= self.size_bytes <= _MAXIMUM_EVIDENCE_TEXT_BYTES:
            raise KnowledgeContractError("size_bytes 必须位于固定证据正文上限内")
        if not isinstance(self.deadline, AbsoluteBuildDeadlineV1):
            raise KnowledgeContractError("证据正文写入缺少绝对截止")


@dataclass(frozen=True, slots=True)
class EvidenceContentWriteResultV1:
    """内容存储确认新建或命中同摘要对象后返回的写入结果。"""

    evidence_unit_ref: str
    content_object_ref: str
    content_digest: bytes
    size_bytes: int
    created_or_verified: bool

    def __post_init__(self) -> None:
        """拒绝未完成 create-if-absent 或摘要、引用、长度不自洽的写入结果。"""

        _require_uuidv7(self.evidence_unit_ref, field_name="evidence_unit_ref")
        digest = _require_bytes32(self.content_digest, field_name="content_digest")
        expected_ref = "sha256:" + digest.hex()
        if require_sha256_v1(self.content_object_ref, field_name="content_object_ref") != expected_ref:
            raise KnowledgeContractError("证据正文写入结果的对象引用与摘要不一致")
        if type(self.size_bytes) is not int or not 1 <= self.size_bytes <= _MAXIMUM_EVIDENCE_TEXT_BYTES:
            raise KnowledgeContractError("证据正文写入结果长度非法")
        if self.created_or_verified is not True:
            raise KnowledgeContractError("证据正文存储必须确认已新建或核对同摘要对象")


def _require_bytes32(value: object, *, field_name: str) -> bytes:
    """核对不可变 32 字节摘要。"""

    if not isinstance(value, bytes) or len(value) != 32:
        raise KnowledgeContractError(f"{field_name} 必须为 32 字节摘要")
    return value


def _require_text(value: object, *, field_name: str) -> str:
    """核对非空 Unicode scalar 文本。"""

    if not isinstance(value, str) or not value:
        raise KnowledgeContractError(f"{field_name} 必须为非空文本")
    require_scalar_unicode_v1(value, field_name=field_name)
    return value
