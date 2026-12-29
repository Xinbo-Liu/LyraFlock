"""一次性任务的结果字段、类型和成功条件；宿主、工作器与应用核验共用同一份定义。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1, QdrantControlActionV1

_UINT64_DECIMAL_TEXT: Final[re.Pattern[str]] = re.compile(r"(?:0|[1-9][0-9]{0,19})")


def read_task_result_uint64_v1(value: object) -> int:
    """把任务结果的规范 uint64 十进制文本读为整数；不接受数值 JSON 或隐式类型转换。"""
    if not isinstance(value, str) or _UINT64_DECIMAL_TEXT.fullmatch(value) is None or int(value) > (1 << 64) - 1:
        raise KnowledgeContractError("task_result_uint64_invalid")
    return int(value)


class ProducerResultFieldTypeV1(StrEnum):
    """已登记任务结果允许的字段类型。"""

    BOOLEAN = "boolean"
    SHA256 = "sha256"
    TEXT = "text"
    UINT64 = "uint64"
    UUIDV7 = "uuidv7"
    INTEGER = "integer"


class ProducerResultPredicateOperatorV1(StrEnum):
    """成功谓词允许的来源。"""

    EQUALS = "equals"
    EQUALS_AUTHORITATIVE = "equals_authoritative"
    EQUALS_TASK_INPUT = "equals_task_input"


@dataclass(frozen=True, slots=True)
class ProducerResultFieldV1:
    """声明一个权威回读字段及其严格类型。"""

    field_name: str
    field_type: ProducerResultFieldTypeV1


@dataclass(frozen=True, slots=True)
class ProducerResultSuccessPredicateV1:
    """声明结果字段必须满足的来源或常量关系。"""

    field_name: str
    operator: ProducerResultPredicateOperatorV1
    expected: object | None = None


@dataclass(frozen=True, slots=True)
class ProducerResultProfileV1:
    """绑定一个已登记任务、结果字段和成功条件。"""

    profile_id: str
    task_type: OutboxTaskTypeV1
    result_fields: tuple[ProducerResultFieldV1, ...]
    success_predicates: tuple[ProducerResultSuccessPredicateV1, ...]

    @property
    def result_field_names(self) -> tuple[str, ...]:
        """按登记顺序返回权威回读必须提供的字段。

        返回:
            tuple[str, ...]: 当前 profile 中不重复且顺序固定的结果字段名。
        """

        return tuple(contract.field_name for contract in self.result_fields)


def _field(name: str, field_type: ProducerResultFieldTypeV1) -> ProducerResultFieldV1:
    return ProducerResultFieldV1(name, field_type)


def _predicate(
    name: str,
    operator: ProducerResultPredicateOperatorV1,
    expected: object | None = None,
) -> ProducerResultSuccessPredicateV1:
    return ProducerResultSuccessPredicateV1(name, operator, expected)


_BOOL: Final[ProducerResultFieldTypeV1] = ProducerResultFieldTypeV1.BOOLEAN
_SHA: Final[ProducerResultFieldTypeV1] = ProducerResultFieldTypeV1.SHA256
_TEXT: Final[ProducerResultFieldTypeV1] = ProducerResultFieldTypeV1.TEXT
_UINT64: Final[ProducerResultFieldTypeV1] = ProducerResultFieldTypeV1.UINT64
_UUID7: Final[ProducerResultFieldTypeV1] = ProducerResultFieldTypeV1.UUIDV7
_EQ: Final[ProducerResultPredicateOperatorV1] = ProducerResultPredicateOperatorV1.EQUALS
_AUTH: Final[ProducerResultPredicateOperatorV1] = ProducerResultPredicateOperatorV1.EQUALS_AUTHORITATIVE
_INPUT: Final[ProducerResultPredicateOperatorV1] = ProducerResultPredicateOperatorV1.EQUALS_TASK_INPUT

EVALUATION_EXECUTION_RESULT_PROFILE_V1: Final[ProducerResultProfileV1] = ProducerResultProfileV1(
    "version-evaluation-execution", OutboxTaskTypeV1.RELEASE_EVALUATION,
    (_field("evaluation_definition_digest", _SHA), _field("evaluation_target_identity_digest", _SHA),
     _field("execution_receipt_digest", _SHA), _field("run_ref", _UUID7)),
    (_predicate("evaluation_definition_digest", _INPUT),
     _predicate("evaluation_target_identity_digest", _AUTH), _predicate("execution_receipt_digest", _AUTH),
     _predicate("run_ref", _AUTH)),
)

_ACCESS_CHANGE_PROFILE: Final[ProducerResultProfileV1] = ProducerResultProfileV1(
    "access-change-publish",
    OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH,
    (
        _field("access_revision", _UINT64),
        _field("readback_digest", _SHA),
        _field("readback_matches", _BOOL),
        _field("record_digest", _SHA),
        _field("repository_snapshot_ref", _TEXT),
        _field("space_ref", _UUID7),
    ),
    (
        _predicate("access_revision", _INPUT),
        _predicate("readback_digest", _AUTH),
        _predicate("readback_matches", _EQ, True),
        _predicate("record_digest", _INPUT),
        _predicate("repository_snapshot_ref", _AUTH),
        _predicate("space_ref", _INPUT),
    ),
)

_QDRANT_CONTROL_PROFILE: Final[ProducerResultProfileV1] = ProducerResultProfileV1(
    "qdrant-control",
    OutboxTaskTypeV1.QDRANT_CONTROL,
    (
        _field("action_code", _TEXT),
        _field("observed_postcondition_digest", _SHA),
        _field("requested_postcondition_matches", _BOOL),
        _field("target_ref", _TEXT),
    ),
    (
        _predicate("action_code", _INPUT),
        _predicate("observed_postcondition_digest", _AUTH),
        _predicate("requested_postcondition_matches", _EQ, True),
        _predicate("target_ref", _INPUT),
    ),
)

_DELETION_PROFILE: Final[ProducerResultProfileV1] = ProducerResultProfileV1(
    "deletion",
    OutboxTaskTypeV1.DELETION,
    (
        _field("absence_probe_digest", _SHA),
        _field("obligation_ref", _UUID7),
        _field("target_absent", _BOOL),
        _field("target_kind", _TEXT),
        _field("target_ref", _TEXT),
    ),
    (
        _predicate("absence_probe_digest", _AUTH),
        _predicate("obligation_ref", _INPUT),
        _predicate("target_absent", _EQ, True),
        _predicate("target_kind", _INPUT),
        _predicate("target_ref", _INPUT),
    ),
)

APPLICATION_DELETION_RESULT_PROFILE_V1: Final[ProducerResultProfileV1] = ProducerResultProfileV1(
    "deletion", OutboxTaskTypeV1.DELETION,
    (
        _field("application_database_identity_digest", _SHA),
        _field("cleanup_revision", ProducerResultFieldTypeV1.INTEGER),
        _field("completed_at", _TEXT),
        _field("deletion_obligation_ref", _UUID7),
        _field("external_record_inventory_digest", _SHA),
        _field("logical_record_inventory_digest", _SHA),
        _field("new_backup_safe_after", _TEXT),
        _field("physical_inventory_digest", _SHA),
        _field("relation_rewrite_inventory_digest", _SHA),
        _field("result_digest", _SHA),
        _field("wal_retired_through", _TEXT),
    ),
    (),  # 时间、原义务及稳定身份关系由中立 DTO 和应用核验器共同核验。
)

_QDRANT_WRITER_REVOKE_PROFILE: Final[ProducerResultProfileV1] = ProducerResultProfileV1(
    "qdrant-control",
    OutboxTaskTypeV1.QDRANT_CONTROL,
    (
        _field("action_code", _TEXT),
        _field("attempt_ref", _UUID7),
        _field("collection_ref", _TEXT),
        _field("collection_schema_digest", _SHA),
        _field("observed_postcondition_digest", _SHA),
        _field("point_evidence_inventory_digest", _SHA),
        _field("qdrant_record_count", _UINT64),
        _field("qdrant_record_inventory_digest", _SHA),
        _field("requested_postcondition_matches", _BOOL),
        _field("target_ref", _TEXT),
        _field("writer_credential_negative_probe_verified", _BOOL),
        _field("writer_credential_ref", _TEXT),
    ),
    (
        _predicate("action_code", _INPUT),
        _predicate("attempt_ref", _INPUT),
        _predicate("collection_ref", _INPUT),
        _predicate("collection_schema_digest", _AUTH),
        _predicate("observed_postcondition_digest", _AUTH),
        _predicate("point_evidence_inventory_digest", _AUTH),
        _predicate("qdrant_record_count", _AUTH),
        _predicate("qdrant_record_inventory_digest", _AUTH),
        _predicate("requested_postcondition_matches", _EQ, True),
        _predicate("target_ref", _INPUT),
        _predicate("writer_credential_negative_probe_verified", _EQ, True),
        _predicate("writer_credential_ref", _INPUT),
    ),
)

_PRODUCER_RESULT_PROFILES_V1: Final[Mapping[OutboxTaskTypeV1, ProducerResultProfileV1]] = MappingProxyType(
    {
        OutboxTaskTypeV1.QDRANT_CONTROL: _QDRANT_CONTROL_PROFILE,
        OutboxTaskTypeV1.DELETION: _DELETION_PROFILE,
        OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH: _ACCESS_CHANGE_PROFILE,
        OutboxTaskTypeV1.RELEASE_EVALUATION: EVALUATION_EXECUTION_RESULT_PROFILE_V1,
    }
)
PRODUCER_RESULT_TASK_TYPES_V1: Final[frozenset[OutboxTaskTypeV1]] = frozenset(_PRODUCER_RESULT_PROFILES_V1)


def require_producer_result_profile_v1(
    task_type: OutboxTaskTypeV1,
    *,
    task_input: Mapping[str, object] | None = None,
) -> ProducerResultProfileV1:
    """按已登记任务和原输入选择结果变体；不授予执行或业务完成权限。"""
    if not isinstance(task_type, OutboxTaskTypeV1) or task_type not in _PRODUCER_RESULT_PROFILES_V1:
        raise KnowledgeContractError("producer_result_profile_unregistered")
    profile = _PRODUCER_RESULT_PROFILES_V1[task_type]
    if task_input is None:
        return profile
    if (task_type is OutboxTaskTypeV1.DELETION and task_input.get("target_kind") in {"cache", "grounded_answer"}
            and "server_governance_context" in task_input):
        return APPLICATION_DELETION_RESULT_PROFILE_V1
    if (task_type is not OutboxTaskTypeV1.QDRANT_CONTROL
            or task_input.get("action_code") != QdrantControlActionV1.WRITER_CREDENTIAL_REVOKE.value):
        return profile
    required = ("attempt_ref", "collection_ref", "writer_credential_ref", "target_ref")
    if (any(not isinstance(task_input.get(name), str) or not task_input[name] for name in required)
            or task_input["target_ref"] != task_input["writer_credential_ref"]):
        raise KnowledgeContractError("producer_result_task_input_missing")
    return _QDRANT_WRITER_REVOKE_PROFILE
