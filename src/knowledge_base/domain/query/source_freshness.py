"""构建时核定资料全集并封存摘要；读取时核对该版本的固定成员，不补造实时授权。"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from types import MappingProxyType

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    require_uuidv7_v1,
)

FRESHNESS_POLICY_V1: Mapping[str, object] = MappingProxyType(
    {
        "schema_version": 1,
        "time_intent": "current",
        "required_currentness": "current",
        "required_access_state": "readable",
        "conflict_policy": "preserve_explicit_groups_for_query_guard",
        "rights_effective_comparison": "inclusive",
        "rights_expiry_comparison": "exclusive",
        "business_effective_comparison": "metadata_only",
        "valid_through_rule": "earliest_selected_rights_expiry",
    }
)


def build_freshness_projection_v1(
    *,
    space_ref: str,
    knowledge_version_ref: str,
    access_revision: int,
    evaluated_at: str,
    sources: Sequence[Mapping[str, object]],
    lineages: Sequence[Mapping[str, object]],
    snapshot_ref: str,
) -> dict[str, object]:
    """按冻结三个规范输入产生快照；冲突事实必须明确存在，不以空值回填未知评审。

    参数:
        space_ref（str）表示当前独立知识库空间的 UUIDv7 引用。
        knowledge_version_ref（str）表示本次核验或累计所绑定的知识版本 UUIDv7 引用。
        access_revision（int）表示本次真实 PostgreSQL 观察到的空间访问版本。
        evaluated_at（str）表示同一真实数据库事务的规范 UTC 观察时间。
        sources（Sequence[Mapping[str, object]]）表示受理时选定的来源版本；调用方已重新核对其当前授权。
        lineages（Sequence[Mapping[str, object]]）表示受理时封存的相关来源关系；后续版本不混入本次构建。
        snapshot_ref（str）表示将随快照登记的唯一 UUIDv7 引用。

    返回:
        dict[str, object]: 包含三个规范输入摘要、有效截止及完整来源事实的快照对象。
    """

    if not sources:
        raise KnowledgeContractError("build_freshness_sources_empty")
    ordered_sources = sorted(sources, key=lambda row: (_text(row, "source_ref"), _text(row, "source_version_ref")))
    ordered_lineages = sorted(
        lineages,
        key=lambda row: (_text(row, "source_version_ref"), _text(row, "source_lineage_ref")),
    )
    evaluated = _time(evaluated_at)
    deadlines: list[datetime] = []
    source_items: list[dict[str, object]] = []
    states: list[dict[str, object]] = []
    conflict_groups: dict[str, set[str]] = {}
    for row in ordered_sources:
        if (
            row.get("currentness") != "current"
            or row.get("access_state") != "readable"
            or "conflict_group_ref" not in row
        ):
            raise KnowledgeContractError("build_freshness_governance_missing")
        conflict_group = row["conflict_group_ref"]
        if conflict_group is not None:
            if not isinstance(conflict_group, str):
                raise KnowledgeContractError("build_governance_review_shape_invalid")
            require_uuidv7_v1(conflict_group, field_name="conflict_group_ref")
            conflict_groups.setdefault(conflict_group, set()).add(_text(row, "source_version_ref"))
        effective = _time(_text(row, "rights_effective_at"))
        expiry = _optional_time(row, "rights_expires_at")
        if evaluated < effective or (expiry is not None and evaluated >= expiry):
            raise KnowledgeContractError("build_freshness_rights_not_effective")
        business_at = row.get("business_effective_at")
        if business_at is not None:
            # 业务日期属于原资料事实；只核 UTC 格式，不把未来计划的日期当成访问期限。
            _time(_text(row, "business_effective_at"))
        if expiry is not None:
            deadlines.append(expiry)
        source_items.append(
            {
                key: row.get(key)
                for key in (
                    "source_ref",
                    "source_version_ref",
                    "access_state",
                    "currentness",
                    "conflict_group_ref",
                    "business_effective_at",
                    "business_timezone",
                    "rights_effective_at",
                    "rights_expires_at",
                )
            }
        )
        states.append(
            {
                key: row.get(key)
                for key in (
                    "source_ref",
                    "source_version_ref",
                    "current_source_version_ref",
                    "currentness",
                    "access_state",
                    "conflict_group_ref",
                )
            }
        )
    if any(len(members) < 2 for members in conflict_groups.values()):
        raise KnowledgeContractError("build_governance_review_shape_invalid")
    header: dict[str, object] = {
        "schema_version": 1,
        "space_ref": space_ref,
        "knowledge_version_ref": knowledge_version_ref,
    }
    universe = {
        **header,
        "source_versions": [{key: row[key] for key in ("source_ref", "source_version_ref")} for row in ordered_sources],
    }
    supersession = {**header, "source_states": states, "lineage_declarations": ordered_lineages}
    universe_digest = _digest(universe)
    supersession_digest = _digest(supersession)
    policy_digest = _digest(FRESHNESS_POLICY_V1)
    valid_through = min(deadlines).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ") if deadlines else None
    document = {
        **header,
        "freshness_snapshot_ref": snapshot_ref,
        "access_revision": access_revision,
        "source_version_universe_digest": universe_digest,
        "source_items": source_items,
        "supersession_digest": supersession_digest,
        "freshness_policy_digest": policy_digest,
        "evaluated_at": evaluated_at,
        "valid_through": valid_through,
    }
    encoded = canonical_json_bytes_v1(document)
    return {
        "freshness_snapshot_ref": snapshot_ref,
        "access_revision": access_revision,
        "source_items": source_items,
        "source_version_universe_digest_hex": universe_digest[7:],
        "supersession_digest_hex": supersession_digest[7:],
        "freshness_policy_digest_hex": policy_digest[7:],
        "evaluated_at": evaluated_at,
        "valid_through": valid_through,
        "snapshot_digest_hex": hashlib.sha256(encoded).hexdigest(),
        "snapshot_digest_input_canonical_bytes_hex": encoded.hex(),
    }


def verify_sealed_freshness_v1(
    *, space_ref: str, knowledge_version_ref: str, snapshot_ref: str,
    current_access_revision: int, observed_at: datetime,
    snapshot: Mapping[str, object], sources: Sequence[Mapping[str, object]],
) -> None:
    """核对已封存版本的来源和摘要，访问变更不改写构建事实。

    构建提交负责完整来源关系和候选全集的核定。这里验证原封存记录及不可变来源字段，
    不要求后来上传的资料已包含于旧版本，也不把构建时的可读状态用作本次授权。
    有效期、来源状态与 ACL 由调用方对本次材料重新判断。
    """
    revision = snapshot.get("access_revision")
    if (type(revision) is not int or not 1 <= revision <= current_access_revision
            or snapshot.get("knowledge_version_ref") != knowledge_version_ref
            or snapshot.get("freshness_snapshot_ref") != snapshot_ref):
        raise KnowledgeContractError("sealed_freshness_identity_invalid")
    evaluated = _time(_text(snapshot, "evaluated_at"))
    expiry = _optional_time(snapshot, "valid_through")
    if evaluated > observed_at or (expiry is not None and expiry <= evaluated):
        raise KnowledgeContractError("sealed_freshness_time_invalid")
    items = snapshot.get("source_items")
    if not isinstance(items, list) or not items or any(not isinstance(item, Mapping) for item in items):
        raise KnowledgeContractError("sealed_freshness_members_invalid")
    by_ref = {_text(row, "source_version_ref"): row for row in sources}
    references = [_text(item, "source_version_ref") for item in items]
    if len(by_ref) != len(sources) or len(set(references)) != len(references) or set(references) != set(by_ref):
        raise KnowledgeContractError("sealed_freshness_members_invalid")
    for item in items:
        if item.get("currentness") != "current" or item.get("access_state") != "readable":
            raise KnowledgeContractError("sealed_freshness_members_invalid")
        source = by_ref[_text(item, "source_version_ref")]
        # 回收、撤权属于实时状态；其余字段属于这一来源版本的固定资料和构建评阅。
        for key in ("source_ref", "source_version_ref", "business_effective_at", "business_timezone",
                    "rights_effective_at", "rights_expires_at", "conflict_group_ref", "currentness"):
            if key not in item or key not in source:
                raise KnowledgeContractError("sealed_freshness_source_incomplete")
            original, current = item.get(key), source.get(key)
            if key in {"business_effective_at", "rights_effective_at", "rights_expires_at"}:
                original = _time(original) if isinstance(original, str) else original
                current = _time(current) if isinstance(current, str) else current
            if original != current:
                raise KnowledgeContractError("sealed_freshness_source_changed")
    header = {"schema_version": 1, "space_ref": space_ref, "knowledge_version_ref": knowledge_version_ref}
    universe = {**header, "source_versions": [
        {key: item[key] for key in ("source_ref", "source_version_ref")} for item in items
    ]}
    if _digest(universe)[7:] != snapshot.get("source_version_universe_digest_hex"):
        raise KnowledgeContractError("sealed_freshness_members_invalid")
    document: dict[str, object] = {
        **header, "freshness_snapshot_ref": snapshot_ref, "access_revision": revision, "source_items": items,
        "evaluated_at": evaluated.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "valid_through": None if expiry is None else expiry.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
    }
    for key in ("source_version_universe_digest", "supersession_digest", "freshness_policy_digest"):
        digest = _text(snapshot, key + "_hex")
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise KnowledgeContractError("sealed_freshness_digest_invalid")
        document[key] = "sha256:" + digest
    if (_digest(FRESHNESS_POLICY_V1) != document["freshness_policy_digest"]
            or _digest(document)[7:] != snapshot.get("snapshot_digest_hex")):
        raise KnowledgeContractError("sealed_freshness_digest_invalid")


def _text(row: Mapping[str, object], key: str) -> str:
    """读取必需文本，不提供缺省事实。"""
    value = row.get(key)
    if not isinstance(value, str) or not value:
        raise KnowledgeContractError("build_finalization_text_invalid")
    return value


def _optional_time(row: Mapping[str, object], key: str) -> datetime | None:
    """空值代表明确无截止；缺失字段仍是完整性错误。"""
    if key not in row:
        raise KnowledgeContractError("build_finalization_time_missing")
    return None if row[key] is None else _time(_text(row, key))


def _time(value: str) -> datetime:
    """统一 PostgreSQL UTC 时间，拒绝无时区值。"""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() != UTC.utcoffset(parsed):
        raise KnowledgeContractError("build_finalization_time_invalid")
    return parsed.astimezone(UTC)


def _digest(value: Mapping[str, object]) -> str:
    """对冻结规范对象求 SHA-256。"""
    return "sha256:" + hashlib.sha256(canonical_json_bytes_v1(value)).hexdigest()
