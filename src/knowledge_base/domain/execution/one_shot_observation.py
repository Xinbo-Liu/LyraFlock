"""绑定已登记的一次性任务与独立宿主读回记录；不含数据库或供应商读能力。"""

from __future__ import annotations

import hmac
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import Final

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
)
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.domain.execution.task_result import (
    PRODUCER_RESULT_TASK_TYPES_V1,
    require_producer_result_profile_v1,
)
from knowledge_base.domain.governance.governed_deletion import require_application_terminal_binding_v1
from knowledge_base.domain.governance.outbox import OutboxTaskStateV1, OutboxTaskTypeV1, OutboxTaskV1

_SHA256_TEXT: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}")
_FIELD_NAME: Final[re.Pattern[str]] = re.compile(r"[a-z][a-z0-9_]{0,127}")
_UTC_TIMESTAMP: Final[re.Pattern[str]] = re.compile(
    r"(?:[0-9]{4})-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])"
    r"T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]\.[0-9]{6}Z"
)
_RECORD_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "schema_version",
        "outbox_ref",
        "operation_ref",
        "attempt_count",
        "task_code",
        "task_input_digest",
        "producer_profile_digest",
        "task_result_profile_id",
        "result_fields",
        "observed_at",
        "record_digest",
    }
)


def encode_producer_result_record_v1(
    *, task: OneShotTaskInputV1, artifact_digest: str, result_profile_id: str, started_at: str, completed_at: str,
    result: Mapping[str, object], outcome: str, execution_receipt: bytes | None = None,
) -> bytes:
    """容器工作器与评测宿主使用相同的任务结果记录格式；执行回执只能随原评测任务保存，质量结论另行采纳。"""
    body: dict[str, object] = {
        "schema_version": 1, "outbox_ref": task.outbox_ref, "operation_ref": task.operation_ref,
        "task_code": task.task_code, "task_result_profile_id": result_profile_id,
        "candidate_lock_digest": task.candidate_lock_digest, "version_manifest_digest": task.version_manifest_digest,
        "input_digest": task.input_digest, "producer_artifact_digest": artifact_digest,
        "started_at": started_at, "completed_at": completed_at, "outcome": outcome, "result": result,
    }
    if execution_receipt is not None:
        if task.task_code != OutboxTaskTypeV1.RELEASE_EVALUATION.value:
            raise KnowledgeContractError("execution_receipt_task_invalid")
        body["execution_receipt"] = decode_canonical_json_object_v1(execution_receipt, field_name="execution_receipt")
    body["record_digest"] = "sha256:" + sha256(canonical_json_bytes_v1(body)).hexdigest()
    return canonical_json_bytes_v1(body)


def require_one_shot_terminal_binding_v1(
    task: OutboxTaskV1, original: OneShotTaskInputV1,
) -> Mapping[str, object] | None:
    """核对数据库已采用终态与原任务同尝试的绑定，不重新领取或解析宿主身份。

    参数:
        task（OutboxTaskV1）表示数据库读回的任务；身份、尝试、终态和结果摘要须与原执行一致。
        original（OneShotTaskInputV1）表示宿主残留保存的原任务输入，作为身份和载荷比对依据。

    返回:
        Mapping[str, object] | None: 应用删除的完整结果供宿主适配器继续核验；其他任务返回空。

    异常:
        KnowledgeContractError: 任务身份、终态或已采用结果摘要不一致时拒绝清理授权。
    """
    if (original.task_code == OutboxTaskTypeV1.DELETION.value
            and original.task_input_object().get("target_kind") in {"cache", "grounded_answer"}
            and "server_governance_context" in original.task_input_object()):
        return require_application_terminal_binding_v1(task, original)
    payload = task.payload_object()
    result = payload.pop("server_verified_result", None)
    payload.pop("reconciliation", None)
    if (
        task.task_type not in PRODUCER_RESULT_TASK_TYPES_V1
        or task.task_type.value != original.task_code
        or task.outbox_ref != original.outbox_ref or task.operation_ref != original.operation_ref
        or task.attempt_count != original.attempt_count or task.database_claimed_at != original.database_claimed_at
        or task.state not in {OutboxTaskStateV1.SUCCEEDED, OutboxTaskStateV1.FAILED}
        or task.completed_at is None or task.external_result_digest is None
        or canonical_json_bytes_v1(payload) != canonical_json_bytes_v1(original.task_input_object())
    ):
        raise KnowledgeContractError("one_shot_terminal_task_identity_invalid")
    if task.state is OutboxTaskStateV1.SUCCEEDED and (
        not isinstance(result, Mapping)
        or sha256(canonical_json_bytes_v1(result)).digest() != task.external_result_digest
    ):
        raise KnowledgeContractError("one_shot_terminal_result_digest_mismatch")
    return None


@dataclass(frozen=True, slots=True)
class OneShotTaskObservationContextV1:
    """把已领取任务、broker 输入与 producer profile 固定为一次读回身份。"""

    task: OutboxTaskV1
    task_input: OneShotTaskInputV1
    producer_profile_digest: str
    task_result_profile_id: str
    result_field_names: tuple[str, ...]

    def __post_init__(self) -> None:
        """拒绝任务、独占处理锚点、payload 或结果字段顺序与请求不一致。"""

        task = self.task
        task_input = self.task_input
        expected_profile_id: str | None = None
        if isinstance(task, OutboxTaskV1) and task.task_type in PRODUCER_RESULT_TASK_TYPES_V1:
            try:
                expected_profile_id = require_producer_result_profile_v1(
                    task.task_type,
                    task_input=task.payload_object(),
                ).profile_id
            except KnowledgeContractError:
                expected_profile_id = None
        if (
            not isinstance(task, OutboxTaskV1)
            or task.task_type not in PRODUCER_RESULT_TASK_TYPES_V1
            or task.state is not OutboxTaskStateV1.RUNNING
            or task.database_claimed_at is None
            or not isinstance(task_input, OneShotTaskInputV1)
            or task_input.outbox_ref != task.outbox_ref
            or task_input.operation_ref != task.operation_ref
            or task_input.attempt_count != task.attempt_count
            or task_input.task_code != task.task_type.value
            or task_input.database_claimed_at != task.database_claimed_at
            or _SHA256_TEXT.fullmatch(self.producer_profile_digest) is None
            or self.task_result_profile_id != expected_profile_id
            or not self.result_field_names
            or len(self.result_field_names) != len(set(self.result_field_names))
            or any(_FIELD_NAME.fullmatch(name) is None for name in self.result_field_names)
        ):
            raise KnowledgeContractError("one-shot observation 上下文身份无效")
        expected_payload = {key: value for key, value in task.payload_object().items() if key != "reconciliation"}
        if task_input.task_input_object() != expected_payload:
            raise KnowledgeContractError("one-shot observation payload 与 broker 输入不一致")

    @property
    def result_field_names_digest(self) -> str:
        """按 profile 声明顺序摘要规范字段名数组，不把集合排序后冒充同一身份。

        返回:
            str: 返回由规范字段计算、用于身份比对的 SHA-256 摘要。
        """

        return task_result_field_names_digest_v1(self.result_field_names)

    def broker_arguments(self) -> dict[str, object]:
        """生成第五 broker 动作唯一允许的八个身份参数。

        返回:
            dict[str, object]: 返回绑定任务、尝试、生产者画像与结果字段身份的八字段参数对象。
        """

        return {
            "outbox_ref": self.task.outbox_ref,
            "operation_ref": self.task.operation_ref,
            "attempt_count": self.task.attempt_count,
            "task_code": self.task.task_type.value,
            "task_input_digest": self.task_input.input_digest,
            "producer_profile_digest": self.producer_profile_digest,
            "task_result_profile_id": self.task_result_profile_id,
            "result_field_names_digest": self.result_field_names_digest,
        }

    def parse_record(self, raw: bytes) -> tuple[Mapping[str, object], bytes | None]:
        """核对 sealed record 自摘要、完整身份和结果字段后返回隔离副本。

        参数:
            raw（bytes）表示尚未解码且必须先完成结构和边界校验的输入。

        返回:
            tuple[Mapping[str, object], bytes | None]: 返回权威结果字段及可选的有界持久化事实。
        """

        result_fields, _record_digest, persistence = parse_authoritative_observation_record_v1(
            raw,
            broker_identity=self.broker_arguments(),
            result_field_names=self.result_field_names,
        )
        return result_fields, persistence


def parse_authoritative_observation_record_v1(
    raw: bytes,
    *,
    broker_identity: Mapping[str, object],
    result_field_names: tuple[str, ...],
) -> tuple[Mapping[str, object], str, bytes | None]:
    """独立验证宿主/客户端共用的规范记录并返回结果副本及自摘要。

    参数:
        raw（bytes）表示尚未解码且必须先完成结构和边界校验的输入。
        broker_identity（Mapping[str, object]）表示当前 broker 请求中已独立验证的八字段身份对象。
        result_field_names（tuple[str, ...]）表示生产者画像按声明顺序限定的结果字段名。

    返回:
        tuple[Mapping[str, object], str, bytes | None]: 返回结果字段、自摘要和有界持久化事实。
    """

    required_identity_fields = (
        "outbox_ref",
        "operation_ref",
        "attempt_count",
        "task_code",
        "task_input_digest",
        "producer_profile_digest",
        "task_result_profile_id",
    )
    if set(broker_identity) != {
        *required_identity_fields,
        "result_field_names_digest",
    } or task_result_field_names_digest_v1(result_field_names) != broker_identity.get("result_field_names_digest"):
        raise KnowledgeContractError("one-shot observation broker 身份无效")
    try:
        document = decode_canonical_json_object_v1(
            raw,
            field_name="one-shot authoritative observation",
        )
        expected = _RECORD_FIELDS
        persistence = None
        if document.get("task_code") == OutboxTaskTypeV1.RELEASE_EVALUATION.value:
            expected = expected | {"verified_persistence"}
            value = document.get("verified_persistence")
            if not isinstance(value, Mapping):
                raise ValueError("evaluation persistence missing")
            persistence = canonical_json_bytes_v1(value)
            if not 0 < len(persistence) <= 16_384:
                raise ValueError("evaluation persistence unbounded")
        if (
            set(document) != expected
            or type(document.get("schema_version")) is not int
            or document["schema_version"] != 1
            or type(document.get("attempt_count")) is not int
        ):
            raise ValueError("record fields")
        for field_name in required_identity_fields:
            if document.get(field_name) != broker_identity[field_name]:
                raise ValueError("record identity")
        observed_at = document.get("observed_at")
        if not isinstance(observed_at, str) or _UTC_TIMESTAMP.fullmatch(observed_at) is None:
            raise ValueError("observed_at")
        parsed_at = datetime.fromisoformat(observed_at[:-1] + "+00:00") if observed_at.endswith("Z") else None
        if parsed_at is None or parsed_at.tzinfo is None or parsed_at.utcoffset() != UTC.utcoffset(parsed_at):
            raise ValueError("observed_at")
        result_fields = document.get("result_fields")
        if not isinstance(result_fields, Mapping) or set(result_fields) != set(result_field_names):
            raise ValueError("result fields")
        body = {key: value for key, value in document.items() if key != "record_digest"}
        expected_digest = "sha256:" + sha256(canonical_json_bytes_v1(body)).hexdigest()
        supplied_digest = document.get("record_digest")
        if not isinstance(supplied_digest, str) or not hmac.compare_digest(
            supplied_digest,
            expected_digest,
        ):
            raise ValueError("record digest")
        return dict(result_fields), supplied_digest, persistence
    except (KnowledgeContractError, TypeError, ValueError):
        raise KnowledgeContractError("one-shot observation 记录无效") from None


def task_result_field_names_digest_v1(result_field_names: tuple[str, ...]) -> str:
    """按声明顺序计算字段名数组摘要，供客户端和宿主独立重算。

    参数:
        result_field_names（tuple[str, ...]）表示顺序参与摘要且不允许重复的结果字段名元组。

    返回:
        str: 返回保持声明顺序的字段名数组 ``sha256:`` 摘要。
    """

    if (
        not isinstance(result_field_names, tuple)
        or not result_field_names
        or len(result_field_names) != len(set(result_field_names))
        or any(_FIELD_NAME.fullmatch(name) is None for name in result_field_names)
    ):
        raise KnowledgeContractError("one-shot observation 字段名无效")
    encoded = json.dumps(
        list(result_field_names),
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + sha256(encoded).hexdigest()


__all__ = [
    "OneShotTaskObservationContextV1",
    "parse_authoritative_observation_record_v1",
    "task_result_field_names_digest_v1",
    "require_one_shot_terminal_binding_v1",
]
