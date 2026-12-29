"""知识查询的内部候选、阈值和元数据记录；不定义第二个应用查询协议。"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from fractions import Fraction

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    decode_json_object_v1,
    require_uuidv7_v1,
)
from agent_contracts.knowledge.query_result import KnowledgeMissingActiveVersionV1, KnowledgeResultReason
from knowledge_base.domain.foundation.canonical import is_sha256_v1


class KnowledgeQueryFailure(RuntimeError):
    """携带固定原因及可选目录缺失事实；不得把正文、策略或被拒数量带入错误。"""

    def __init__(self, reason: KnowledgeResultReason, *,
                 missing_active_version: KnowledgeMissingActiveVersionV1 | None = None) -> None:
        """将受控失败限制为中立结果已登记的原因。

        参数:
            reason（KnowledgeResultReason）表示中立查询结果允许的固定失败原因，不接受自由正文错误信息。
            missing_active_version（KnowledgeMissingActiveVersionV1 | None）仅用于目录已确认活动版本缺失的事实。
        """
        if type(reason) is not KnowledgeResultReason:
            raise TypeError("knowledge query failure reason invalid")
        if ((reason is KnowledgeResultReason.ACTIVE_VERSION_MISSING) != (missing_active_version is not None)
                or missing_active_version is not None
                and type(missing_active_version) is not KnowledgeMissingActiveVersionV1):
            raise TypeError("knowledge query missing version invalid")
        self.reason = reason
        self.missing_active_version = missing_active_version
        super().__init__(reason.value)


def require_query_digest_v1(value: object) -> str:
    """核对小写带算法摘要；所有目录和索引比较仍使用原值。

    参数:
        value（object）表示待校验的原始带算法摘要值。

    返回:
        str: 已核规范形态的原摘要文本。
    """
    if not is_sha256_v1(value):
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
    return value


@dataclass(frozen=True, slots=True, repr=False)
class QueryIndexHitV1:
    """一个通道返回的固定不可变负载；没有正文或可选择的文件路径。"""

    evidence_unit_ref: str
    score: float
    material_ref: str
    source_ref: str = field(kw_only=True)
    unit_identity_digest: str
    dense_input_digest: str
    lexical_input_digest: str
    required_relations_digest: str
    point_write_digest: str

    def __post_init__(self) -> None:
        """拒绝非有限分数和不属于冻结负载身份域的字段值。"""
        require_uuidv7_v1(self.evidence_unit_ref, field_name="evidence_unit_ref")
        require_uuidv7_v1(self.material_ref, field_name="material_ref")
        require_uuidv7_v1(self.source_ref, field_name="source_ref")
        if type(self.score) is not float or not math.isfinite(self.score):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        for value in (
            self.unit_identity_digest,
            self.dense_input_digest,
            self.lexical_input_digest,
            self.required_relations_digest,
            self.point_write_digest,
        ):
            require_query_digest_v1(value)

    @property
    def payload_identity(self) -> tuple[str, ...]:
        """两通道同点必须逐项相同，不以 UUID 相等忽略负载变更。

        返回:
            tuple[str, ...]: 同点跨通道必须相等的原负载字段序列。
        """
        return (
            self.material_ref,
            self.source_ref,
            self.unit_identity_digest,
            self.dense_input_digest,
            self.lexical_input_digest,
            self.required_relations_digest,
            self.point_write_digest,
        )


@dataclass(frozen=True, slots=True, repr=False)
class QueryRankedCandidateV1:
    """精确有理数融合后的候选，保留两个真实单通道排名。"""

    hit: QueryIndexHitV1
    lexical_rank: int | None
    dense_rank: int | None
    fused_rank: int
    exact_rank: int | None = None
    rrf_score: Fraction = field(init=False)

    def __post_init__(self) -> None:
        """排名从一开始；精确候选不伪造混合检索分数。"""
        if type(self.hit) is not QueryIndexHitV1 or type(self.fused_rank) is not int or self.fused_rank < 1:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        for rank in (self.lexical_rank, self.dense_rank):
            if rank is not None and (type(rank) is not int or not 1 <= rank <= 50):
                raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        if self.exact_rank is not None:
            if (
                type(self.exact_rank) is not int
                or self.exact_rank < 1
                or self.lexical_rank is not None
                or self.dense_rank is not None
            ):
                raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        elif self.lexical_rank is None and self.dense_rank is None:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        object.__setattr__(
            self,
            "rrf_score",
            sum(
                (Fraction(1, 60 + rank) for rank in (self.lexical_rank, self.dense_rank) if rank is not None),
                Fraction(),
            ),
        )


@dataclass(frozen=True, slots=True, repr=False)
class QueryCatalogRecordV1:
    """固定目录读取函数的一条规范元数据，内部以不可变字节持有。"""

    record_kind: str
    record_ref: str
    canonical_bytes: bytes

    def __post_init__(self) -> None:
        """只接受查询确实使用的关系种类，未知或非规范 JSON 失败关闭。"""
        if (
            self.record_kind
            not in {
                "space",
                "knowledge_version",
                "retrieval_manifest",
                "freshness_snapshot",
                "source",
                "source_version",
                "material",
                "material_acl_binding",
                "acl_policy",
                "evidence_unit",
                "source_lineage",
                "identifier_alias",
                "source_rights_basis",
                "source_rights_declaration",
                "canonical_document",
                "reauthorization_context",
                "permanent_revocation",
                "evaluation_target_context",
                "analysis_header",
                "analysis_material",
                "analysis_authority_context",
                "analysis_report_policy",
                "analysis_guard_observed",
                "analysis_policy_change",
            }
            or not isinstance(self.record_ref, str)
            or not self.record_ref
        ):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        if not isinstance(self.canonical_bytes, bytes):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        try:
            decode_canonical_json_object_v1(self.canonical_bytes, field_name="query_catalog_record")
        except KnowledgeContractError as error:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED) from error

    def to_object(self) -> dict[str, object]:
        """返回一次局部解码值，消费者不能改写已核对记录。

        返回:
            dict[str, object]: 独立可读副本，修改它不能改变本对象已经绑定的规范字节。
        """
        # 构造时已验证不可变字节的规范身份；每次只解码独立副本，不重复规范编码。
        return dict(decode_json_object_v1(self.canonical_bytes, field_name="query_catalog_record"))


@dataclass(frozen=True, slots=True)
class QuerySufficiencyThresholdsV1:
    """离线评测使用的证据相关性阈值；正式查询只记录分数与排名，不采用该阈值。"""

    best_dense_cosine: str

    def __post_init__(self) -> None:
        """逐项核对候选合同的精确类型和允许域。"""
        if not -1 <= query_decimal_v1(self.best_dense_cosine) <= 1:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)

    @classmethod
    def from_verified_evidence(cls, values: Mapping[str, object]) -> QuerySufficiencyThresholdsV1:
        """从已核验的评测校准记录构造阈值，只检查字段及数值范围。

        参数:
            values（Mapping[str, object]）表示校准记录的阈值字段；安装和校准身份由读取该记录的适配器核验。

        返回:
            QuerySufficiencyThresholdsV1: 闭集字段和范围有效的阈值对象，不新增通过证明。
        """
        if set(values) != {"best_dense_cosine"}:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        cosine = values["best_dense_cosine"]
        if type(cosine) is not str:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        return cls(cosine)

    def accepts_cosine(self, cosine: Decimal | None) -> bool:
        """只比较实际证据的语义分数；缺失向量结果不能由名次或数量补足。"""
        return cosine is not None and cosine >= Decimal(self.best_dense_cosine)


def query_decimal_v1(value: object) -> Decimal:
    """规范十进制必须无指数、负零或多余尾零，避免隐式浮点阈值变化。

    参数:
        value（object）表示待校验的原始十进制值，不接受浮点替代。

    返回:
        Decimal: 保留原数值且符合规范表示的 Decimal。
    """
    # 指数文本本来就不属于规范值域，必须在定点展开前拒绝，不能由短输入分配巨型输出。
    if not isinstance(value, str) or not value or len(value) > 128 or "e" in value.lower():
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
    try:
        number = Decimal(value)
        if not number.is_finite():
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        canonical = format(number, "f")
    except (InvalidOperation, ValueError) as error:
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED) from error
    if "." in canonical:
        canonical = canonical.rstrip("0").rstrip(".")
    if canonical != value or value == "-0":
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
    return number


def query_records_digest_v1(records: tuple[QueryCatalogRecordV1, ...]) -> str:
    """只对已经完整取得的实际关系集合求值，空命中也有真实空集合摘要。

    参数:
        records（tuple[QueryCatalogRecordV1, ...]）表示同一调用取得的完整原始目录记录集合。

    返回:
        str: 按固定顺序覆盖完整目录记录集合的 SHA-256。
    """
    from hashlib import sha256

    identities = [(row.record_kind, row.record_ref) for row in records]
    if len(set(identities)) != len(identities):
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
    document = [
        {"record_kind": row.record_kind, "record_ref": row.record_ref, "record": row.to_object()}
        for row in sorted(records, key=lambda value: (value.record_kind.encode(), value.record_ref.encode()))
    ]
    return "sha256:" + sha256(canonical_json_bytes_v1({"schema_version": 1, "records": document})).hexdigest()
