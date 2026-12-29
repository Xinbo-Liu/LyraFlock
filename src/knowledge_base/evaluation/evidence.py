"""按原始业务定位映射标准证据；不以实现点标识、文本相似度或人工补分替代映射。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime

from agent_contracts.knowledge.evidence import BusinessTimeContextV1, EvidenceLocatorV1
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    require_uuidv7_v1,
)
from knowledge_base.domain.foundation.canonical import is_sha256_v1


def require_evaluation_digest_v1(value: str) -> None:
    """沿用控制面与运行时统一的带算法小写 SHA-256 摘要表示。

    参数:
        value（str）表示必须包含 sha256: 前缀的完整对象摘要。
    """
    if type(value) is not str or not is_sha256_v1(value):
        raise KnowledgeContractError("evaluation_digest_invalid")


@dataclass(frozen=True, slots=True)
class EvaluationEvidenceObservationV1:
    """检索或引用的实际业务定位投影；字段来自观测，不能从标准答案补齐。"""

    space_ref: str
    source_ref: str
    source_version_ref: str
    material_ref: str
    locator: EvidenceLocatorV1
    content_identity_digest: str
    business_time: BusinessTimeContextV1
    acl_policy_digest: str

    def __post_init__(self) -> None:
        """核齐空间、来源版本、完整定位与当前访问规则，拒绝缺项。"""
        for name in ("space_ref", "source_ref", "source_version_ref", "material_ref"):
            require_uuidv7_v1(getattr(self, name), field_name=name)
        if type(self.locator) is not EvidenceLocatorV1 or type(self.business_time) is not BusinessTimeContextV1:
            raise KnowledgeContractError("evaluation_evidence_metadata_invalid")
        for value in (self.content_identity_digest, self.acl_policy_digest):
            require_evaluation_digest_v1(value)

    def to_object(self) -> dict[str, object]:
        """形成合同要求的业务字段，不包含点标识、正文或文件路径。

        返回:
            dict[str, object]: 可独立修改的完整定位投影。
        """
        locator = dict(self.locator.to_object())
        return {
            "space_ref": self.space_ref,
            "source_ref": self.source_ref,
            "source_version_ref": self.source_version_ref,
            "material_ref": self.material_ref,
            "locator_kind": locator.pop("locator_kind"),
            "locator_value": locator,
            "content_identity_digest": self.content_identity_digest,
            "business_time": {
                "business_effective_at": _time(self.business_time.business_effective_at),
                "business_timezone": self.business_time.business_timezone,
                "valid_through": (None if self.business_time.valid_through is None else
                                  _time(self.business_time.valid_through)),
            },
            "acl_policy_digest": self.acl_policy_digest,
        }

    def content_identity_object(self) -> dict[str, object]:
        """标准事实匹配与内容评阅绑定资料含义；访问规则和期限由实际使用处重新检查。

        保留来源版本、材料、内容摘要、完整定位和业务日期，避免仅因权限续期重复评阅同一回答。
        该对象没有访问授权字段，不能转换成可读凭据或替代本次标准证据的完整匹配。
        """
        value = self.to_object()
        value.pop("acl_policy_digest")
        value["business_time"] = {
            "business_effective_at": _time(self.business_time.business_effective_at),
            "business_timezone": self.business_time.business_timezone,
        }
        return value


@dataclass(frozen=True, slots=True)
class EvaluationEvidenceAtomV1:
    """独立整理的标准证据原子；其唯一摘要覆盖全部业务定位字段。"""

    evidence_atom_ref: str
    expected: EvaluationEvidenceObservationV1
    evidence_atom_digest: str

    def __post_init__(self) -> None:
        """只接受完整规范内容的原摘要，不能在加载时自动修补错误摘要。"""
        require_uuidv7_v1(self.evidence_atom_ref, field_name="evidence_atom_ref")
        if type(self.expected) is not EvaluationEvidenceObservationV1:
            raise KnowledgeContractError("evaluation_evidence_atom_invalid")
        require_evaluation_digest_v1(self.evidence_atom_digest)
        document = {"evidence_atom_ref": self.evidence_atom_ref, **self.expected.to_object()}
        if "sha256:" + hashlib.sha256(canonical_json_bytes_v1(document)).hexdigest() != self.evidence_atom_digest:
            raise KnowledgeContractError("evaluation_evidence_atom_digest_mismatch")


@dataclass(frozen=True, slots=True)
class EvaluationEvidenceAtomMappingV1:
    """一条实际结果的映射，失败仍占原排名且不暴露其他空间的标准证据。"""

    rank: int
    evidence_atom_ref: str | None
    failure_code: str | None

    def __post_init__(self) -> None:
        """要求成功恰有一个原子，失败恰有闭集原因，排名不压缩。"""
        if type(self.rank) is not int or self.rank < 1:
            raise KnowledgeContractError("evaluation_mapping_rank_invalid")
        if self.failure_code is None:
            require_uuidv7_v1(self.evidence_atom_ref, field_name="evidence_atom_ref")
        elif self.evidence_atom_ref is not None or self.failure_code not in {
            "cross_space", "no_match", "multiple_matches", "source_version_mismatch", "identity_mismatch",
        }:
            raise KnowledgeContractError("evaluation_mapping_result_invalid")


class EvaluationEvidenceMapperV1:
    """为一次冻结数据集建立内存索引；索引只存标准定位，不保存评测通过结论。"""

    def __init__(self, *, space_ref: str, atoms: tuple[EvaluationEvidenceAtomV1, ...]) -> None:
        """拒绝跨空间清单和重复原子引用，保留重复业务定位以准确报告多匹配。

        参数:
            space_ref（str）表示当前数据集唯一空间。
            atoms（tuple[EvaluationEvidenceAtomV1, ...]）表示已核摘要的全部冻结标准原子。
        """
        require_uuidv7_v1(space_ref, field_name="space_ref")
        if type(atoms) is not tuple:
            raise KnowledgeContractError("evaluation_atoms_invalid")
        self._space_ref = space_ref
        self._exact: dict[bytes, list[str]] = {}
        self._source_versions: dict[str, set[str]] = {}
        refs: set[str] = set()
        for atom in atoms:
            if (
                type(atom) is not EvaluationEvidenceAtomV1
                or atom.expected.space_ref != space_ref
                or atom.evidence_atom_ref in refs
            ):
                raise KnowledgeContractError("evaluation_atom_inventory_invalid")
            refs.add(atom.evidence_atom_ref)
            key = canonical_json_bytes_v1(atom.expected.content_identity_object())
            self._exact.setdefault(key, []).append(atom.evidence_atom_ref)
            self._source_versions.setdefault(atom.expected.source_ref, set()).add(atom.expected.source_version_ref)

    def map_ranked(
        self, observed: tuple[EvaluationEvidenceObservationV1, ...],
    ) -> tuple[EvaluationEvidenceAtomMappingV1, ...]:
        """逐条保留实际顺序，零或多匹配一律失败，不从后续命中补第一名。

        参数:
            observed（tuple[EvaluationEvidenceObservationV1, ...]）表示实际通道按排名返回的完整定位。

        返回:
            tuple[EvaluationEvidenceAtomMappingV1, ...]: 与观测逐项等长的映射结果。
        """
        if type(observed) is not tuple or any(type(item) is not EvaluationEvidenceObservationV1 for item in observed):
            raise KnowledgeContractError("evaluation_observations_invalid")
        result: list[EvaluationEvidenceAtomMappingV1] = []
        for rank, item in enumerate(observed, 1):
            matches = self._exact.get(canonical_json_bytes_v1(item.content_identity_object()), [])
            failure: str | None
            if item.space_ref != self._space_ref:
                failure = "cross_space"
            elif len(matches) > 1:
                failure = "multiple_matches"
            elif matches:
                failure = None
            elif item.source_ref not in self._source_versions:
                failure = "no_match"
            elif item.source_version_ref not in self._source_versions[item.source_ref]:
                failure = "source_version_mismatch"
            else:
                failure = "identity_mismatch"
            result.append(EvaluationEvidenceAtomMappingV1(rank, matches[0] if failure is None else None, failure))
        return tuple(result)


def _time(value: datetime | None) -> str | None:
    """保留显式空业务时间，其余按 UTC 六位微秒编码。

    参数:
        value（datetime | None）表示运行时已经验证为 UTC 的业务时间。

    返回:
        str | None: 规范时间或原显式空值。
    """
    return None if value is None else value.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
