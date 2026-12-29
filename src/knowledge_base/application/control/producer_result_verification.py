"""独立核验已登记的控制、删除、访问变化发布和评测退出结果。

本模块不运行工作容器，也不信任 producer 自报的成功字段。它先绑定数据库任务、
知识合同基线和任务输入，再把 producer 结果与独立实际回读逐字段比较。正式恢复
允许独立观察完整证明任务目标，或在原生产者退出后确认 PostgreSQL 删除尚未完成；
应用删除保留其专属终止和恢复证据合同。
"""

from __future__ import annotations

import hmac
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Final

from agent_contracts.knowledge.maintenance import ApplicationPostgresDeletionResultV1
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    decode_json_object_v1,
    require_uuidv7_v1,
)
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.domain.execution.task_observation import (
    AuthoritativeTaskObservationV1,
    TaskObservationContractError,
)
from knowledge_base.domain.execution.task_result import (
    APPLICATION_DELETION_RESULT_PROFILE_V1,
    EVALUATION_EXECUTION_RESULT_PROFILE_V1,
    ProducerResultFieldTypeV1,
    ProducerResultPredicateOperatorV1,
    ProducerResultProfileV1,
    read_task_result_uint64_v1,
    require_producer_result_profile_v1,
)
from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
from knowledge_base.domain.governance.deletion import POSTGRES_DELETION_TARGET_KINDS_V1
from knowledge_base.domain.governance.governed_deletion import GovernedApplicationDeletionBindingV1
from knowledge_base.domain.governance.outbox import (
    OneShotWorkerFailureV1,
    OutboxTaskCompletionV1,
    OutboxTaskStateV1,
    OutboxTaskTypeV1,
    OutboxTaskV1,
)
from knowledge_base.evaluation.ending import EvaluationExecutionReceiptV1
from knowledge_base.ports.task_observation import IndependentTaskObservationPortV1

_MAXIMUM_PRODUCER_RESULT_BYTES: Final[int] = 1_048_576
_SCHEMA_VERSION: Final[int] = 1
_MAX_UINT64: Final[int] = (1 << 64) - 1
_SHA256_TEXT: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}")
_CONTROL_CHARACTER: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")
_ENVELOPE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "schema_version",
        "outbox_ref",
        "operation_ref",
        "task_code",
        "task_result_profile_id",
        "candidate_lock_digest",
        "version_manifest_digest",
        "input_digest",
        "producer_artifact_digest",
        "started_at",
        "completed_at",
        "outcome",
        "result",
        "record_digest",
    }
)


class ProducerResultVerificationError(RuntimeError):
    """任务身份、权威回读或成功条件未通过。"""

    def __init__(self, failure_code: str) -> None:
        """保存独立核验失败的稳定机器码，不传播原始上游结果。

        参数:
            failure_code（str）表示任务身份、权威回读或成功谓词的固定失败分类。
        """

        super().__init__(failure_code)
        self.failure_code = failure_code


@dataclass(frozen=True, slots=True, init=False)
class IndependentlyVerifiedTaskResultV1:
    """保存已经通过权威回读的规范业务结果。"""

    verified_persistence_bytes: bytes | None
    _result_bytes: bytes = field(repr=False)

    def __init__(self, *, result: Mapping[str, object], verified_persistence_bytes: bytes | None = None) -> None:
        """把权威结果复制为规范 JSON 字节，隔离调用方后续修改。

        参数:
            result（Mapping[str, object]）表示已经通过字段类型和成功谓词核验的权威结果。
        """

        try:
            result_bytes = canonical_json_bytes_v1(result)
        except KnowledgeContractError:
            raise ProducerResultVerificationError("producer_result_observation_invalid") from None
        object.__setattr__(self, "verified_persistence_bytes", verified_persistence_bytes)
        object.__setattr__(self, "_result_bytes", result_bytes)

    @property
    def result_digest(self) -> bytes:
        """返回权威结果规范字节的 SHA-256。

        返回:
            bytes: 长度为 32 字节且可持久化比对的结果摘要。
        """

        return sha256(self._result_bytes).digest()

    def result_object(self) -> dict[str, object]:
        """返回数据库完成函数可直接使用的全新对象。

        返回:
            dict[str, object]: 从内部规范字节重新解码、与调用方原映射隔离的结果副本。
        """

        try:
            result = decode_canonical_json_object_v1(
                self._result_bytes,
                field_name="independently verified task result",
            )
        except KnowledgeContractError:
            raise ProducerResultVerificationError("producer_result_observation_invalid") from None
        return dict(result)


def _profile_for_task_v1(task: OutboxTaskV1) -> ProducerResultProfileV1:
    """共享结果定义只选择字段，应用删除另核原治理权限和任务绑定。"""
    try:
        profile = require_producer_result_profile_v1(task.task_type, task_input=task.payload_object())
    except KnowledgeContractError as error:
        raise ProducerResultVerificationError(str(error)) from None
    if profile is APPLICATION_DELETION_RESULT_PROFILE_V1:
        GovernedApplicationDeletionBindingV1.from_task(task)
    return profile


def verify_producer_result_record_v1(
    *,
    producer_result_bytes: bytes | None,
    producer_exit_code: int | None,
    task: OutboxTaskV1,
    task_input: OneShotTaskInputV1,
    version_baseline: KnowledgeContractBaselineV1,
    producer_artifact_digest: str,
    observation_port: IndependentTaskObservationPortV1,
) -> OutboxTaskCompletionV1:
    """绑定同一任务输入与独立实际回读，形成唯一完成建议。

    参数:
        producer_result_bytes（bytes | None）表示完整规范执行记录；正式恢复时可缺失。
        producer_exit_code（int | None）表示宿主独立核实的原生产者退出码。
        task（OutboxTaskV1）表示数据库当前处于运行态的同一待办任务。
        task_input（OneShotTaskInputV1）表示启动前密封且已由工作器消费的任务输入。
        version_baseline（KnowledgeContractBaselineV1）表示当前发布选中的知识合同身份。
        producer_artifact_digest（str）表示本次执行的生产者制品 SHA-256 身份。
        observation_port（IndependentTaskObservationPortV1）表示独立读取该任务外部事实的端口。

    返回:
        OutboxTaskCompletionV1: 按生产者结果记录、原任务输入和身份与授权状态形成成功、可重试失败或结果未知建议。
    """

    if not isinstance(task, OutboxTaskV1) or task.state is not OutboxTaskStateV1.RUNNING:
        raise ProducerResultVerificationError("producer_result_task_identity_invalid")
    if not isinstance(version_baseline, KnowledgeContractBaselineV1):
        raise ProducerResultVerificationError("producer_result_version_baseline_invalid")
    _require_task_input_identity_v1(task=task, task_input=task_input, version_baseline=version_baseline)
    profile = _profile_for_task_v1(task)
    worker_result: Mapping[str, object] | None = None
    worker_failure: OneShotWorkerFailureV1 | None = None
    if producer_result_bytes is None:
        if not task.reconcile_only or profile is APPLICATION_DELETION_RESULT_PROFILE_V1:
            raise ProducerResultVerificationError("producer_result_record_invalid")
    else:
        document = _parse_producer_result_record_v1(producer_result_bytes)
        worker_result = _bind_producer_result_envelope_v1(
            document=document,
            task=task,
            task_input=task_input,
            profile=profile,
            producer_artifact_digest=producer_artifact_digest,
        )
        _verify_record_digest_v1(document)
        if document["outcome"] == "failed":
            worker_failure = OneShotWorkerFailureV1.from_object(worker_result)
            worker_result = None
        else:
            try:
                _validate_result_v1(
                    worker_result, profile=profile, failure_code="producer_result_result_fields_invalid",
                )
            except ProducerResultVerificationError:
                if not task.reconcile_only or task.task_type is not OutboxTaskTypeV1.QDRANT_CONTROL:
                    raise
                # 原生产者结果记录的身份和摘要仍须有效；结果不可用时仅由本次独立观察确认实际后置状态。
                # 不修写原记录，也不重新执行已经退出的生产者。
                worker_result = None
        if not task.reconcile_only and (worker_failure is not None or (
            producer_exit_code != 0 and profile is not EVALUATION_EXECUTION_RESULT_PROFILE_V1
        )):
            return OutboxTaskCompletionV1.still_unknown(worker_failure=worker_failure)
    try:
        observation = observation_port.read_authoritative_observation(
            task=task,
            task_result_profile_id=profile.profile_id,
            result_field_names=profile.result_field_names,
        )
    except TaskObservationContractError:
        if worker_failure is not None:
            return OutboxTaskCompletionV1.still_unknown(worker_failure=worker_failure)
        raise ProducerResultVerificationError("producer_result_observation_invalid") from None
    try:
        if (task.reconcile_only and task.task_type is OutboxTaskTypeV1.DELETION
                and task.payload_object().get("target_kind") in POSTGRES_DELETION_TARGET_KINDS_V1):
            result, _persistence = _read_registered_observation_v1(task=task, observation=observation, profile=profile)
            if not _requested_postcondition_matches_v1(result=result, task=task, profile=profile):
                # 回查只证明删除尚未完成，不声称没有发生任何维护副作用。
                # 原生产者退出由宿主独立核实；字段、目标和义务不匹配仍拒绝。
                if type(producer_exit_code) is not int or not 0 <= producer_exit_code <= 255:
                    return OutboxTaskCompletionV1.still_unknown(worker_failure=worker_failure)
                return OutboxTaskCompletionV1(
                    terminal_state=OutboxTaskStateV1.FAILED,
                    external_result_digest=sha256(canonical_json_bytes_v1(result)).digest(),
                    verified_result=result,
                    worker_failure=worker_failure,
                )
        if task.task_type is OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH:
            verified = verify_access_change_publish_v1(task=task, observation=observation, worker_result=worker_result)
        elif profile is EVALUATION_EXECUTION_RESULT_PROFILE_V1:
            verified = _verify_registered_task_result_v1(
                task=task, observation=observation, worker_result=worker_result)
            receipt = EvaluationExecutionReceiptV1.from_canonical_bytes(verified.verified_persistence_bytes or b"")
            if producer_result_bytes is not None and "execution_receipt" in document:
                claimed_receipt = document["execution_receipt"]
                if (not isinstance(claimed_receipt, Mapping)
                        or canonical_json_bytes_v1(claimed_receipt) != verified.verified_persistence_bytes):
                    raise ProducerResultVerificationError("evaluation_execution_receipt_conflict")
            if not task.reconcile_only and producer_exit_code != receipt.producer_exit_code:
                raise ProducerResultVerificationError("evaluation_execution_exit_mismatch")
        elif worker_result is None:
            if profile is APPLICATION_DELETION_RESULT_PROFILE_V1:
                raise ProducerResultVerificationError("producer_result_record_invalid")
            verified = _verify_registered_task_result_v1(task=task, observation=observation, worker_result=None)
        else:
            verifier = verify_deletion_v1 if task.task_type is OutboxTaskTypeV1.DELETION else verify_qdrant_control_v1
            verified = verifier(task=task, observation=observation, worker_result=worker_result)
    except ProducerResultVerificationError:
        if worker_failure is not None:
            return OutboxTaskCompletionV1.still_unknown(worker_failure=worker_failure)
        raise
    return OutboxTaskCompletionV1(
        terminal_state=OutboxTaskStateV1.SUCCEEDED,
        external_result_digest=verified.result_digest,
        verified_result=verified.result_object(),
        verified_persistence_bytes=verified.verified_persistence_bytes,
        worker_failure=worker_failure,
    )


def verify_qdrant_control_v1(
    *,
    task: OutboxTaskV1,
    observation: AuthoritativeTaskObservationV1,
    worker_result: Mapping[str, object],
) -> IndependentlyVerifiedTaskResultV1:
    """要求权威 Qdrant 后置状态与 producer 结果逐字段相同。

    参数:
        task（OutboxTaskV1）表示定义目标与动作输入的数据库待办任务。
        observation（AuthoritativeTaskObservationV1）表示独立 Qdrant 回读形成的权威观察。
        worker_result（Mapping[str, object]）表示生产者结果记录中的业务字段映射。

    返回:
        IndependentlyVerifiedTaskResultV1: 已同时满足字段类型、成功谓词和逐字节一致性的结果。
    """

    if task.task_type is not OutboxTaskTypeV1.QDRANT_CONTROL:
        raise ProducerResultVerificationError("producer_result_task_identity_invalid")
    return _verify_registered_task_result_v1(task=task, observation=observation, worker_result=worker_result)


def verify_deletion_v1(
    *, task: OutboxTaskV1, observation: AuthoritativeTaskObservationV1, worker_result: Mapping[str, object],
) -> IndependentlyVerifiedTaskResultV1:
    """按目标登记的结果形状核验删除义务及独立回读。

    应用数据库删除核对原义务、作用修订及稳定身份，独立观察的备份安全时间和完成时间
    不得早于生产者；其他删除结果须与独立回读逐字段一致。

    参数:
        task（OutboxTaskV1）表示当前已领取并仍持有数据库处理权的删除任务。
        observation（AuthoritativeTaskObservationV1）表示独立观察器重新取得的完整权威结果。
        worker_result（Mapping[str, object]）表示生产者按该目标结果形状输出的业务字段。

    返回:
        IndependentlyVerifiedTaskResultV1: 已通过字段、成功谓词及独立回读核验的完成输入。
    """
    if task.task_type is not OutboxTaskTypeV1.DELETION:
        raise ProducerResultVerificationError("producer_result_task_identity_invalid")
    if _profile_for_task_v1(task) is APPLICATION_DELETION_RESULT_PROFILE_V1:
        return _verify_application_deletion_v1(task=task, observation=observation, worker_result=worker_result)
    return _verify_registered_task_result_v1(task=task, observation=observation, worker_result=worker_result)


def _verify_application_deletion_v1(
    *, task: OutboxTaskV1, observation: AuthoritativeTaskObservationV1, worker_result: Mapping[str, object],
) -> IndependentlyVerifiedTaskResultV1:
    """两次独立回读分别核验摘要与截止，并比对同一数据库及外部清单的稳定身份。"""
    if (
        not isinstance(observation, AuthoritativeTaskObservationV1)
        or observation.outbox_ref != task.outbox_ref or observation.operation_ref != task.operation_ref
        or observation.task_code != task.task_type.value or observation.task_result_profile_id != "deletion"
        or observation.verified_persistence_bytes is not None
    ):
        raise ProducerResultVerificationError("producer_result_observation_identity_mismatch")
    try:
        binding = GovernedApplicationDeletionBindingV1.from_task(task)
        _require_utc_text_v1(task.payload_object().get("due_at"))
        if task.database_claimed_at is None:
            raise ValueError("application original claim missing")
        due_at = task.database_claimed_at + timedelta(seconds=300)
        producer = ApplicationPostgresDeletionResultV1.from_object(worker_result)
        observed = ApplicationPostgresDeletionResultV1.from_object(observation.result_object())
        producer.verify_for(binding, due_at)
        observed.verify_for(binding, due_at)
        if (
            observed.application_database_identity_digest != producer.application_database_identity_digest
            or observed.external_record_inventory_digest != producer.external_record_inventory_digest
            or observed.cleanup_revision != producer.cleanup_revision
            or observed.logical_record_inventory_digest != producer.logical_record_inventory_digest
            or observed.relation_rewrite_inventory_digest != producer.relation_rewrite_inventory_digest
            or observed.physical_inventory_digest != producer.physical_inventory_digest
            or observed.wal_retired_through != producer.wal_retired_through
            or observed.new_backup_safe_after < producer.new_backup_safe_after
            or observed.completed_at < producer.completed_at
        ):
            raise ValueError("application independent observation mismatch")
    except (ValueError, TaskObservationContractError):
        raise ProducerResultVerificationError("producer_result_result_not_independently_confirmed") from None
    return IndependentlyVerifiedTaskResultV1(result=observed.to_object())


def verify_access_change_publish_v1(
    *,
    task: OutboxTaskV1,
    observation: AuthoritativeTaskObservationV1,
    worker_result: Mapping[str, object] | None,
) -> IndependentlyVerifiedTaskResultV1:
    """要求独立 Restic 解密回读与原数据库规范记录和工作器结果相同。

    参数:
        task（OutboxTaskV1）表示持有原规范记录及其摘要的已领取发布任务。
        observation（AuthoritativeTaskObservationV1）表示独立容器只读解密形成的六字段观察。
        worker_result（Mapping[str, object] | None）表示实际工作器结果；仅访问发布对账可为空。

    返回:
        IndependentlyVerifiedTaskResultV1: 已核对原记录摘要与独立回读的受控完成输入。
    """
    if task.task_type is not OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH:
        raise ProducerResultVerificationError("producer_result_task_identity_invalid")
    verified = _verify_registered_task_result_v1(task=task, observation=observation, worker_result=worker_result)
    result = verified.result_object()
    if result["readback_digest"] != result["record_digest"]:
        raise ProducerResultVerificationError("producer_result_success_predicate_failed")
    return verified


def _verify_registered_task_result_v1(
    *,
    task: OutboxTaskV1,
    observation: AuthoritativeTaskObservationV1,
    worker_result: Mapping[str, object] | None,
) -> IndependentlyVerifiedTaskResultV1:
    """复用唯一记录核验流程，逐字段比较登记任务的 producer 与独立观察结果。"""
    profile = _profile_for_task_v1(task)
    result, persistence = _read_registered_observation_v1(task=task, observation=observation, profile=profile)
    if not _requested_postcondition_matches_v1(result=result, task=task, profile=profile):
        raise ProducerResultVerificationError("producer_result_success_predicate_failed")
    if worker_result is None:
        if not task.reconcile_only or profile is APPLICATION_DELETION_RESULT_PROFILE_V1:
            raise ProducerResultVerificationError("producer_result_record_invalid")
        return IndependentlyVerifiedTaskResultV1(result=result, verified_persistence_bytes=persistence)
    _validate_result_v1(worker_result, profile=profile, failure_code="producer_result_result_fields_invalid")
    try:
        worker_bytes = canonical_json_bytes_v1(worker_result)
        independent_bytes = canonical_json_bytes_v1(result)
    except KnowledgeContractError:
        raise ProducerResultVerificationError("producer_result_result_fields_invalid") from None
    if not hmac.compare_digest(worker_bytes, independent_bytes):
        raise ProducerResultVerificationError("producer_result_result_not_independently_confirmed")
    return IndependentlyVerifiedTaskResultV1(result=result, verified_persistence_bytes=persistence)


def _read_registered_observation_v1(
    *, task: OutboxTaskV1, observation: AuthoritativeTaskObservationV1, profile: ProducerResultProfileV1,
) -> tuple[dict[str, object], bytes | None]:
    """统一校验独立回查的身份、闭集字段和持久化证据；不把读取成功视为目标完成。"""
    if not isinstance(observation, AuthoritativeTaskObservationV1):
        raise ProducerResultVerificationError("producer_result_observation_invalid")
    if (
        observation.outbox_ref != task.outbox_ref
        or observation.operation_ref != task.operation_ref
        or observation.task_code != task.task_type.value
        or observation.task_result_profile_id != profile.profile_id
    ):
        raise ProducerResultVerificationError("producer_result_observation_identity_mismatch")
    try:
        result = observation.result_object()
    except TaskObservationContractError:
        raise ProducerResultVerificationError("producer_result_observation_invalid") from None
    persistence = observation.verified_persistence_bytes
    if profile is EVALUATION_EXECUTION_RESULT_PROFILE_V1:
        try:
            receipt = EvaluationExecutionReceiptV1.from_canonical_bytes(persistence or b"")
        except KnowledgeContractError:
            raise ProducerResultVerificationError("evaluation_execution_receipt_invalid") from None
        if (receipt.run_ref != task.outbox_ref or receipt.cleanup_status != "clean" or result != {
            "run_ref": receipt.run_ref, "evaluation_definition_digest": receipt.definition_digest,
            "evaluation_target_identity_digest": receipt.target_identity_digest,
            "execution_receipt_digest": "sha256:" + sha256(persistence or b"").hexdigest(),
        }):
            raise ProducerResultVerificationError("evaluation_execution_receipt_conflict")
    elif persistence is not None:
        raise ProducerResultVerificationError("producer_result_persistence_invalid")
    _validate_result_v1(result, profile=profile, failure_code="producer_result_observation_invalid")
    return result, persistence


def _parse_producer_result_record_v1(producer_result_bytes: bytes) -> dict[str, object]:
    if (
        not isinstance(producer_result_bytes, bytes)
        or not producer_result_bytes
        or len(producer_result_bytes) > _MAXIMUM_PRODUCER_RESULT_BYTES
    ):
        raise ProducerResultVerificationError("producer_result_unreadable_or_invalid")
    try:
        document = decode_json_object_v1(producer_result_bytes, field_name="producer result record")
    except KnowledgeContractError:
        raise ProducerResultVerificationError("producer_result_unreadable_or_invalid") from None
    fields = _ENVELOPE_FIELDS
    if "execution_receipt" in document and document.get("task_code") == OutboxTaskTypeV1.RELEASE_EVALUATION.value:
        fields = fields | {"execution_receipt"}
        receipt = document["execution_receipt"]
        if not isinstance(receipt, Mapping):
            raise ProducerResultVerificationError("evaluation_execution_receipt_invalid")
        try:
            EvaluationExecutionReceiptV1.from_canonical_bytes(canonical_json_bytes_v1(receipt))
        except KnowledgeContractError:
            raise ProducerResultVerificationError("evaluation_execution_receipt_invalid") from None
    if set(document) != fields:
        raise ProducerResultVerificationError("producer_result_envelope_fields_invalid")
    return dict(document)


def _bind_producer_result_envelope_v1(
    *,
    document: Mapping[str, object],
    task: OutboxTaskV1,
    task_input: OneShotTaskInputV1,
    profile: ProducerResultProfileV1,
    producer_artifact_digest: str,
) -> dict[str, object]:
    _require_sha256_v1(producer_artifact_digest)
    expected = {
        "schema_version": _SCHEMA_VERSION,
        "outbox_ref": task.outbox_ref,
        "operation_ref": task.operation_ref,
        "task_code": task.task_type.value,
        "task_result_profile_id": profile.profile_id,
        "candidate_lock_digest": task_input.candidate_lock_digest,
        "version_manifest_digest": task_input.version_manifest_digest,
        "input_digest": task_input.input_digest,
        "producer_artifact_digest": producer_artifact_digest,
    }
    if type(document.get("schema_version")) is not int or any(
        document.get(field_name) != value for field_name, value in expected.items()
    ):
        raise ProducerResultVerificationError("producer_result_identity_mismatch")
    outcome = document.get("outcome")
    if not isinstance(outcome, str) or outcome not in {"failed", "succeeded"}:
        raise ProducerResultVerificationError("producer_result_outcome_invalid")
    started_at = _require_utc_text_v1(document.get("started_at"))
    completed_at = _require_utc_text_v1(document.get("completed_at"))
    if completed_at < started_at:
        raise ProducerResultVerificationError("producer_result_time_invalid")
    _require_sha256_v1(document.get("record_digest"))
    raw_result = document.get("result")
    if not isinstance(raw_result, Mapping) or not all(isinstance(key, str) for key in raw_result):
        raise ProducerResultVerificationError("producer_result_result_fields_invalid")
    worker_result = {str(key): value for key, value in raw_result.items()}
    if outcome == "failed":
        try:
            failure = OneShotWorkerFailureV1.from_object(worker_result)
            if failure.attempt_count != task_input.attempt_count:
                raise ValueError("failure attempt mismatch")
        except ValueError:
            raise ProducerResultVerificationError("producer_result_failure_fields_invalid") from None
        return worker_result
    if profile is APPLICATION_DELETION_RESULT_PROFILE_V1:
        _validate_result_v1(worker_result, profile=profile, failure_code="producer_result_result_fields_invalid")
        application_result = ApplicationPostgresDeletionResultV1.from_object(worker_result)
        # 宿主先在原领取窗口内完成 PostgreSQL 清理，随后启动 worker 核验密封证明。
        # worker 的包络时间只覆盖核验阶段，不能据此倒置宿主清理与 worker 启动的顺序。
        if not (
            task_input.database_claimed_at <= application_result.new_backup_safe_after
            <= application_result.completed_at <= started_at <= completed_at
        ):
            raise ProducerResultVerificationError("producer_result_time_invalid")
    return worker_result


def _require_task_input_identity_v1(
    *,
    task: OutboxTaskV1,
    task_input: object,
    version_baseline: KnowledgeContractBaselineV1,
) -> None:
    if not isinstance(task_input, OneShotTaskInputV1) or task.database_claimed_at is None:
        raise ProducerResultVerificationError("producer_result_task_input_identity_invalid")
    if (
        task_input.outbox_ref != task.outbox_ref
        or task_input.operation_ref != task.operation_ref
        or task_input.attempt_count != task.attempt_count
        or task_input.task_code != task.task_type.value
        or task_input.database_claimed_at != task.database_claimed_at
        or (not task.reconcile_only and (
            task_input.candidate_lock_digest != version_baseline.candidate_lock_digest
            or task_input.version_manifest_digest != version_baseline.version_manifest_digest
        ))
    ):
        raise ProducerResultVerificationError("producer_result_task_input_identity_invalid")
    payload = task.payload_object()
    expected_task_input = {key: value for key, value in payload.items() if key != "reconciliation"}
    try:
        actual_bytes = canonical_json_bytes_v1(task_input.task_input_object())
        expected_bytes = canonical_json_bytes_v1(expected_task_input)
    except (KnowledgeContractError, ValueError):
        raise ProducerResultVerificationError("producer_result_task_input_identity_invalid") from None
    if not hmac.compare_digest(actual_bytes, expected_bytes):
        raise ProducerResultVerificationError("producer_result_task_input_identity_invalid")


def _verify_record_digest_v1(document: Mapping[str, object]) -> None:
    digest_input = {key: value for key, value in document.items() if key != "record_digest"}
    try:
        expected = "sha256:" + sha256(canonical_json_bytes_v1(digest_input)).hexdigest()
    except KnowledgeContractError:
        raise ProducerResultVerificationError("producer_result_record_digest_mismatch") from None
    actual = document["record_digest"]
    if not isinstance(actual, str) or not hmac.compare_digest(actual, expected):
        raise ProducerResultVerificationError("producer_result_record_digest_mismatch")


def _validate_result_v1(
    result: Mapping[str, object],
    *,
    profile: ProducerResultProfileV1,
    failure_code: str,
) -> None:
    if set(result) != set(profile.result_field_names):
        raise ProducerResultVerificationError(failure_code)
    if profile is APPLICATION_DELETION_RESULT_PROFILE_V1:
        try:
            ApplicationPostgresDeletionResultV1.from_object(result)
        except ValueError:
            raise ProducerResultVerificationError(failure_code) from None
        return
    try:
        for contract in profile.result_fields:
            _validate_typed_value_v1(result[contract.field_name], field_type=contract.field_type)
    except ProducerResultVerificationError:
        raise ProducerResultVerificationError(failure_code) from None


def _requested_postcondition_matches_v1(
    *,
    result: Mapping[str, object],
    task: OutboxTaskV1,
    profile: ProducerResultProfileV1,
) -> bool:
    """身份和输入必须逐项匹配；仅登记目标值不满足时返回假，继续核验其余字段。"""
    payload = task.payload_object()
    matches = True
    for predicate in profile.success_predicates:
        actual = result[predicate.field_name]
        if predicate.operator is ProducerResultPredicateOperatorV1.EQUALS:
            expected = predicate.expected
        elif predicate.operator is ProducerResultPredicateOperatorV1.EQUALS_TASK_INPUT:
            if task.task_type is OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH and predicate.field_name == "record_digest":
                if task.payload_digest is None:
                    raise ProducerResultVerificationError("producer_result_task_input_missing")
                expected = "sha256:" + task.payload_digest.hex()
            elif predicate.field_name not in payload:
                raise ProducerResultVerificationError("producer_result_task_input_missing")
            else:
                expected = payload[predicate.field_name]
            field_contract = next(
                contract for contract in profile.result_fields if contract.field_name == predicate.field_name
            )
            if (
                field_contract.field_type is ProducerResultFieldTypeV1.UINT64
                and type(expected) is int
                and 0 <= expected <= _MAX_UINT64
            ):
                expected = str(expected)
        elif predicate.operator is ProducerResultPredicateOperatorV1.EQUALS_AUTHORITATIVE:
            continue
        else:
            raise ProducerResultVerificationError("producer_result_profile_unregistered")
        if actual != expected or type(actual) is not type(expected):
            if predicate.operator is not ProducerResultPredicateOperatorV1.EQUALS:
                raise ProducerResultVerificationError("producer_result_success_predicate_failed")
            matches = False
    return matches


def _validate_typed_value_v1(value: object, *, field_type: ProducerResultFieldTypeV1) -> None:
    if field_type is ProducerResultFieldTypeV1.BOOLEAN:
        if type(value) is not bool:
            raise ProducerResultVerificationError("producer_result_typed_field_invalid")
    elif field_type is ProducerResultFieldTypeV1.SHA256:
        _require_sha256_v1(value)
    elif field_type is ProducerResultFieldTypeV1.TEXT:
        if (
            not isinstance(value, str)
            or not value
            or _CONTROL_CHARACTER.search(value) is not None
            or any(0xD800 <= ord(character) <= 0xDFFF for character in value)
        ):
            raise ProducerResultVerificationError("producer_result_typed_field_invalid")
    elif field_type is ProducerResultFieldTypeV1.UINT64:
        try:
            read_task_result_uint64_v1(value)
        except KnowledgeContractError:
            raise ProducerResultVerificationError("producer_result_typed_field_invalid") from None
    elif field_type is ProducerResultFieldTypeV1.UUIDV7:
        _require_uuidv7_v1(value)
    else:
        raise ProducerResultVerificationError("producer_result_typed_field_invalid")


def _require_sha256_v1(value: object) -> str:
    if not isinstance(value, str) or _SHA256_TEXT.fullmatch(value) is None:
        raise ProducerResultVerificationError("producer_result_typed_field_invalid")
    return value


def _require_uuidv7_v1(value: object) -> str:
    try:
        return require_uuidv7_v1(value, field_name="reference")
    except KnowledgeContractError:
        raise ProducerResultVerificationError("producer_result_typed_field_invalid") from None


def _require_utc_text_v1(value: object) -> datetime:
    if not isinstance(value, str) or not value:
        raise ProducerResultVerificationError("producer_result_time_invalid")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ProducerResultVerificationError("producer_result_time_invalid") from None
    if parsed.utcoffset() != timedelta(0):
        raise ProducerResultVerificationError("producer_result_time_invalid")
    return parsed


__all__ = [
    "IndependentlyVerifiedTaskResultV1",
    "ProducerResultVerificationError",
    "verify_qdrant_control_v1",
    "verify_deletion_v1",
    "verify_producer_result_record_v1",
]
