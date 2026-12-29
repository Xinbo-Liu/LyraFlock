"""导入、显式分享和正文授权共用的 ACL 规范校验。"""
from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    require_uuidv7_v1,
)
from knowledge_base.domain.foundation.canonical import (
    CanonicalSelfDigestObjectV1,
    parse_utc_v1,
    require_enum_text_v1,
    require_exact_fields_v1,
    require_mapping_v1,
    require_nfc_text_v1,
    require_object_sequence_v1,
    require_sorted_unique_texts_v1,
    require_uint_v1,
)

_IDENTITY_SOURCES: Final[frozenset[str]] = frozenset({"workbench"})
_MAX_POLICIES: Final[int] = 1000


@dataclass(frozen=True, slots=True)
class SourceAccessAssignPayloadV1:
    """整份资料的当前目录与材料 ACL 在同一访问修订生效，原清单保持不可变。"""

    source_ref: str
    policy_canonical_bytes: bytes
    _policy: CanonicalSelfDigestObjectV1 = field(init=False, repr=False)

    def __post_init__(self) -> None:
        require_uuidv7_v1(self.source_ref, field_name="source_ref")
        policy = decode_canonical_json_object_v1(self.policy_canonical_bytes, field_name="acl_policy")
        space_ref = require_uuidv7_v1(policy.get("space_ref"), field_name="acl_policy.space_ref")
        envelope, _ = next(iter(validate_acl_policies_v1([policy], space_ref=space_ref).values()))
        object.__setattr__(self, "_policy", envelope)

    @classmethod
    def from_object(cls, value: Mapping[str, object]) -> SourceAccessAssignPayloadV1:
        """核对资料引用和完整 ACL 字段，并冻结已验证策略的规范字节。"""
        require_exact_fields_v1(value, frozenset({"source_ref","acl_policy"}), field_name="source_access")
        source_ref = require_uuidv7_v1(value["source_ref"], field_name="source_ref")
        policy = require_mapping_v1(value["acl_policy"], field_name="acl_policy")
        return cls(source_ref, canonical_json_bytes_v1(policy))

    @property
    def policy(self) -> dict[str, object]:
        """每次解码为独立对象，不允许修改冻结的请求身份。"""
        return dict(decode_canonical_json_object_v1(self.policy_canonical_bytes, field_name="acl_policy"))

    def to_canonical_object(self) -> dict[str, object]:
        """返回原资料身份及独立策略副本，供命令摘要和持久化共同使用。"""
        return {"source_ref": self.source_ref, "acl_policy": self.policy}

    def database_payload(self) -> dict[str, object]:
        """沿现有导入 ACL 登记器核验原规范字节，避免复制登记规则。"""
        policy = self.policy
        return {"source_ref":self.source_ref, "acl_policy":{
            "acl_policy_ref":policy["acl_policy_ref"],"policy_version":policy["policy_version"],
            **self._policy.validation_envelope(),
        }}

_ACL_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "acl_policy_ref",
        "allow",
        "canonical_digest",
        "deny",
        "effective_at",
        "expires_at",
        "policy_kind",
        "policy_version",
        "required_scope_refs",
        "space_ref",
    }
)


_ACL_SELECTOR_FIELDS: Final[frozenset[str]] = frozenset({"department_refs", "position_refs", "user_account_refs"})


_IDENTITY_SELECTOR_FIELDS: Final[frozenset[str]] = frozenset({"identity_source", "ref"})


def validate_acl_policies_v1(
    value: object,
    *,
    space_ref: str,
) -> dict[tuple[str, int, str], tuple[CanonicalSelfDigestObjectV1, str]]:
    """在已验证摘要的私有 ACL 快照上检查结构、选择器及身份唯一性。"""

    rows = require_object_sequence_v1(value, field_name="acl_policies", maximum=_MAX_POLICIES)
    result: dict[tuple[str, int, str], tuple[CanonicalSelfDigestObjectV1, str]] = {}
    previous_key: tuple[bytes, int] | None = None
    for index, row in enumerate(rows):
        prefix = f"acl_policies[{index}]"
        envelope = CanonicalSelfDigestObjectV1.from_mapping(
            row,
            digest_field="canonical_digest",
            field_name=prefix,
        )
        row = decode_canonical_json_object_v1(envelope.full_canonical_bytes, field_name=prefix)
        require_exact_fields_v1(row, _ACL_FIELDS, field_name=prefix)
        if require_uuidv7_v1(row.get("space_ref"), field_name=f"{prefix}.space_ref") != space_ref:
            raise KnowledgeContractError(f"{prefix}.space_ref 与包空间不一致")
        policy_ref = require_uuidv7_v1(row.get("acl_policy_ref"), field_name=f"{prefix}.acl_policy_ref")
        policy_version = require_uint_v1(row.get("policy_version"), field_name=f"{prefix}.policy_version", minimum=1)
        policy_kind = require_enum_text_v1(
            row.get("policy_kind"),
            {"space_authenticated", "restricted"},
            field_name=f"{prefix}.policy_kind",
        )
        nonempty_allow = False
        for selector_name in ("allow", "deny"):
            selector = require_mapping_v1(row.get(selector_name), field_name=f"{prefix}.{selector_name}")
            require_exact_fields_v1(selector, _ACL_SELECTOR_FIELDS, field_name=f"{prefix}.{selector_name}")
            counts = [
                len(
                    _require_sorted_unique_identity_selectors(
                        selector.get(field),
                        field_name=f"{prefix}.{selector_name}.{field}",
                        maximum=10_000,
                    )
                )
                for field in ("user_account_refs", "department_refs", "position_refs")
            ]
            if selector_name == "allow" and any(counts):
                nonempty_allow = True
            if policy_kind == "space_authenticated" and any(counts):
                raise KnowledgeContractError(f"{prefix} 的 space_authenticated 选择器必须为空")
        scopes = require_sorted_unique_texts_v1(
            row.get("required_scope_refs"), field_name=f"{prefix}.required_scope_refs", maximum=10_000
        )
        if policy_kind == "space_authenticated" and scopes:
            raise KnowledgeContractError(f"{prefix} 的 space_authenticated 权限范围必须为空")
        if policy_kind == "restricted" and not nonempty_allow:
            raise KnowledgeContractError(f"{prefix} 的 restricted allow 选择器不得全空")
        effective = parse_utc_v1(row.get("effective_at"), field_name=f"{prefix}.effective_at")
        raw_expires = row.get("expires_at")
        expires = None if raw_expires is None else parse_utc_v1(raw_expires, field_name=f"{prefix}.expires_at")
        if expires is not None and expires <= effective:
            raise KnowledgeContractError(f"{prefix}.expires_at 必须晚于 effective_at")
        key = (policy_ref, policy_version, envelope.digest)
        identity = (uuid.UUID(policy_ref).bytes, policy_version)
        if previous_key is not None and identity <= previous_key:
            raise KnowledgeContractError("acl_policies 未按策略 UUID 字节和修订号严格递增")
        previous_key = identity
        result[key] = (envelope, policy_kind)
    return result


def _require_sorted_unique_identity_selectors(
    value: object, *, field_name: str, maximum: int,
) -> tuple[tuple[str, str], ...]:
    """要求 ACL 选择项保留认证来源，拒绝裸引用及隐式排序修补。"""
    if not isinstance(value, Sequence) or isinstance(value, str | bytes | bytearray) or len(value) > maximum:
        raise KnowledgeContractError(f"{field_name} 必须是有界身份选择项数组")
    pairs: list[tuple[str, str]] = []
    for index, raw in enumerate(value):
        item = require_mapping_v1(raw, field_name=f"{field_name}[{index}]")
        require_exact_fields_v1(item, _IDENTITY_SELECTOR_FIELDS, field_name=f"{field_name}[{index}]")
        source = require_enum_text_v1(item["identity_source"], set(_IDENTITY_SOURCES),
                                    field_name=f"{field_name}[{index}].identity_source")
        reference = require_nfc_text_v1(item["ref"], field_name=f"{field_name}[{index}].ref",
                                      maximum_scalars=256)
        pairs.append((source, reference))
    ordered = sorted(pairs, key=lambda pair: (pair[0].encode("utf-8"), pair[1].encode("utf-8")))
    if pairs != ordered or len(set(pairs)) != len(pairs):
        raise KnowledgeContractError(f"{field_name} 未按来源和引用的 UTF-8 字节严格递增")
    return tuple(pairs)
