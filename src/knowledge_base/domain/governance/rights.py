"""保存使用依据的显式声明、空间规则与资料确认，不从上传身份推断版权归属。"""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import ClassVar, Literal

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    require_scalar_unicode_v1,
    require_uuidv7_v1,
)

ALL_NEW_SOURCES_COVERAGE_V1 = "本空间全部独立新来源"


def _text(value: object, name: str, maximum: int) -> str:
    """限制声明长度及编码；说明允许换行，但不能携带其他控制字符。"""
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise KnowledgeContractError(f"{name}_invalid")
    require_scalar_unicode_v1(value, field_name=name)
    if unicodedata.normalize("NFC", value) != value or any(
        ord(char) < 32 and char != "\n" or ord(char) == 127 for char in value
    ):
        raise KnowledgeContractError(f"{name}_invalid")
    return value


def _utc(value: str, name: str) -> datetime:
    """时间使用固定 UTC 表达，保证同一声明的摘要不因格式变化。"""
    try:
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if instant.tzinfo != UTC or instant.isoformat(timespec="microseconds").replace("+00:00", "Z") != value:
            raise ValueError("noncanonical timestamp")
        return instant
    except (TypeError, ValueError, AttributeError):
        raise KnowledgeContractError(f"{name}_invalid") from None


@dataclass(frozen=True, slots=True)
class SourceUseTermsV1:
    """资料的使用依据、覆盖范围与期限，可作为空间默认规则或版本例外。

    业务场景由空间确定；本声明记录实际使用条件，不从通用用途推断授权。
    未知版权人保留为空；用户明确选择长期使用时，到期时间为 null。
    到期字段必须存在，省略字段不能表示长期有效。
    是否处于使用期由实际确认事务按数据库受理时刻核验。
    """

    title: str
    coverage: str
    basis_kind: Literal["license", "contract", "owner_permission", "publication_terms"]
    evidence_text: str
    rights_holder: str | None
    valid_from: str
    expires_at: str | None

    FIELDS: ClassVar[frozenset[str]] = frozenset({
        "title", "coverage", "basis_kind", "evidence_text", "rights_holder", "valid_from", "expires_at",
    })

    def __post_init__(self) -> None:
        """声明只验证完整性与时间关系，不把操作者声明当成已独立核验的法律事实。"""
        _text(self.title, "rights_title", 80)
        _text(self.coverage, "rights_coverage", 512)
        _text(self.evidence_text, "rights_evidence", 2048)
        if self.basis_kind not in {"license", "contract", "owner_permission", "publication_terms"}:
            raise KnowledgeContractError("rights_basis_kind_invalid")
        if self.rights_holder is not None:
            _text(self.rights_holder, "rights_holder", 256)
        valid_from = _utc(self.valid_from, "rights_valid_from")
        if self.expires_at is not None and valid_from >= _utc(self.expires_at, "rights_expires_at"):
            raise KnowledgeContractError("rights_window_invalid")

    @classmethod
    def from_object(cls, value: object) -> SourceUseTermsV1:
        """从固定字段恢复声明；不接收任意规则表达式或自动授权程序。"""
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping) or set(value) != cls.FIELDS:
            raise KnowledgeContractError("rights_terms_fields_invalid")
        for name in cls.FIELDS - {"rights_holder", "expires_at"}:
            if not isinstance(value[name], str):
                raise KnowledgeContractError("rights_terms_fields_invalid")
        if value["rights_holder"] is not None and not isinstance(value["rights_holder"], str):
            raise KnowledgeContractError("rights_terms_fields_invalid")
        if value["expires_at"] is not None and not isinstance(value["expires_at"], str):
            raise KnowledgeContractError("rights_terms_fields_invalid")
        return cls(**value)

    def to_canonical_object(self) -> dict[str, object]:
        """按原值输出使用声明，不补写版权人、证明位置或业务生效日期。"""
        return {name: getattr(self, name) for name in self.FIELDS}


@dataclass(frozen=True, slots=True)
class SpaceUsageRuleSetPayloadV1:
    """按独立规则修订替换后续确认所用的默认声明，不修改既有资料授权。"""

    operator_ref: str
    expected_rule_revision: int
    terms: SourceUseTermsV1 | None
    operator_identity_source: Literal["workbench"] = field(kw_only=True)
    auto_publish_new_sources: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        """操作者来自受信入口；空声明表示停止后续套用。"""
        _text(self.operator_ref, "rights_operator_ref", 256)
        identity_source: object = self.operator_identity_source
        if type(identity_source) is not str or identity_source not in {"workbench"}:
            raise KnowledgeContractError("rights_operator_identity_source_invalid")
        if "\n" in self.operator_ref:
            raise KnowledgeContractError("rights_operator_ref_invalid")
        if type(self.expected_rule_revision) is not int or not 0 <= self.expected_rule_revision < 2**63 - 1:
            raise KnowledgeContractError("usage_rule_revision_invalid")
        if self.terms is not None and not isinstance(self.terms, SourceUseTermsV1):
            raise KnowledgeContractError("rights_terms_fields_invalid")
        if type(self.auto_publish_new_sources) is not bool or (
            self.auto_publish_new_sources and (self.terms is None or self.terms.coverage != ALL_NEW_SOURCES_COVERAGE_V1)
        ):
            raise KnowledgeContractError("usage_rule_full_coverage_required")

    def to_canonical_object(self) -> dict[str, object]:
        """将规则修订按控制命令既有十进制文本格式编码。"""
        return {
            "operator_identity_source": self.operator_identity_source,
            "operator_ref": self.operator_ref,
            "expected_rule_revision": str(self.expected_rule_revision),
            "terms": None if self.terms is None else self.terms.to_canonical_object(),
            **({"auto_publish_new_sources": True} if self.auto_publish_new_sources else {}),
        }


@dataclass(frozen=True, slots=True)
class SourceRightsConfirmationItemV1:
    """将一个已分析版本绑定到当前空间规则或本次明确补充的例外声明。"""

    source_version_ref: str
    exception_terms: SourceUseTermsV1 | None

    def __post_init__(self) -> None:
        """来源版本引用确定确认对象；空例外只允许套用服务端当前规则。"""
        require_uuidv7_v1(self.source_version_ref, field_name="source_version_ref")
        if self.exception_terms is not None and not isinstance(self.exception_terms, SourceUseTermsV1):
            raise KnowledgeContractError("rights_terms_fields_invalid")


@dataclass(frozen=True, slots=True)
class SourceRightsConfirmPayloadV1:
    """在受理事务中确认有界版本集合，任一版本校验失败时整批回滚。

    已提交的确认记录不因后续访问发布失败而撤销。
    """

    operator_ref: str
    expected_rule_revision: int
    confirmations: tuple[SourceRightsConfirmationItemV1, ...]
    operator_identity_source: Literal["workbench", "space_rule"] = field(kw_only=True)

    def __post_init__(self) -> None:
        """固定版本顺序及去重要求，避免重复确认和不明确的批量结果。"""
        if self.operator_identity_source == "space_rule":
            require_uuidv7_v1(self.operator_ref, field_name="rule_operation_ref")
            if type(self.expected_rule_revision) is not int or not 0 < self.expected_rule_revision < 2**63 - 1:
                raise KnowledgeContractError("usage_rule_revision_invalid")
        else:
            SpaceUsageRuleSetPayloadV1(self.operator_ref, self.expected_rule_revision, None,
                                       operator_identity_source=self.operator_identity_source)
        if type(self.confirmations) is not tuple or not 1 <= len(self.confirmations) <= 50:
            raise KnowledgeContractError("rights_confirmation_count_invalid")
        previous = ""
        for item in self.confirmations:
            if not isinstance(item, SourceRightsConfirmationItemV1) or item.source_version_ref <= previous:
                raise KnowledgeContractError("rights_confirmation_order_invalid")
            if self.operator_identity_source == "space_rule" and item.exception_terms is not None:
                raise KnowledgeContractError("publication_rule_exception_forbidden")
            previous = item.source_version_ref

    def to_canonical_object(self) -> dict[str, object]:
        """请求身份覆盖每个版本及例外；重传不得重新挑选资料或套用新规则。"""
        return {
            "operator_identity_source": self.operator_identity_source,
            "operator_ref": self.operator_ref,
            "expected_rule_revision": str(self.expected_rule_revision),
            "confirmations": [{
                "source_version_ref": item.source_version_ref,
                "exception_terms": None if item.exception_terms is None else item.exception_terms.to_canonical_object(),
            } for item in self.confirmations],
        }
