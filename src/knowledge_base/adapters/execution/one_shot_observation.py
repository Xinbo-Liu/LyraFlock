"""通过同一宿主 broker 的独立 sealed-FD 读回已登记任务的后置条件。"""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING or os.name == "posix":
    import fcntl

from agent_contracts.knowledge.primitives import KnowledgeContractError, decode_canonical_json_object_v1
from host_filesystem.file_identity import same_file_snapshot_v1
from knowledge_base.domain.execution.local_launcher import (
    LocalLauncherFailure,
    OneShotTaskInputV1,
)
from knowledge_base.domain.execution.one_shot_observation import (
    OneShotTaskObservationContextV1,
)
from knowledge_base.domain.execution.task_observation import (
    AuthoritativeTaskObservationV1,
    TaskObservationContractError,
)
from knowledge_base.domain.governance.outbox import OutboxTaskV1
from knowledge_base.ports.task_observation import (
    AuthoritativeObservationBrokerPortV1,
    IndependentTaskObservationPortV1,
)

_MAXIMUM_OBSERVATION_BYTES: Final[int] = 1_048_576
_RESPONSE_IDENTITY_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "outbox_ref",
        "operation_ref",
        "attempt_count",
        "task_code",
        "task_input_digest",
        "producer_profile_digest",
        "task_result_profile_id",
        "result_field_names_digest",
        "record_digest",
    }
)


class BrokeredTaskObservationV1:
    """为已登记单次任务绑定独立读回端口，本对象自身不持任务或 Secret。"""

    def bind_context(
        self,
        *,
        task: OutboxTaskV1,
        task_input: OneShotTaskInputV1,
        producer_profile_digest: str,
        observation_broker: AuthoritativeObservationBrokerPortV1,
    ) -> IndependentTaskObservationPortV1:
        """绑定当前 runtime 的同一连接，确保 producer 结果 FD 已确认后才开始读回。

        参数:
            task（OutboxTaskV1）表示已经由控制面领取且等待独立后置条件核验的任务。
            task_input（OneShotTaskInputV1）表示启动 producer 时使用的精确密封输入。
            producer_profile_digest（str）表示已运行 producer profile 的 SHA-256 身份。
            observation_broker（AuthoritativeObservationBrokerPortV1）表示同一宿主 broker 的认证连接。

        返回:
            IndependentTaskObservationPortV1: 只绑定当前任务、输入、profile 和连接的读回端口。
        """

        return _BoundTaskObservationV1(
            task=task,
            task_input=task_input,
            producer_profile_digest=producer_profile_digest,
            observation_broker=observation_broker,
        )


@dataclass(frozen=True, slots=True)
class _BoundTaskObservationV1:
    """只服务一个已领取任务，并复用其已认证 broker 连接与递增序号。"""

    task: OutboxTaskV1
    task_input: OneShotTaskInputV1
    producer_profile_digest: str
    observation_broker: AuthoritativeObservationBrokerPortV1

    def read_authoritative_observation(
        self,
        *,
        task: OutboxTaskV1,
        task_result_profile_id: str,
        result_field_names: tuple[str, ...],
    ) -> AuthoritativeTaskObservationV1:
        """在同一连接请求按冻结任务配置运行的独立读回，并消费 sealed memfd。"""

        try:
            if task is not self.task:
                raise KnowledgeContractError("observed task instance does not match request")
            context = OneShotTaskObservationContextV1(
                task=task,
                task_input=self.task_input,
                producer_profile_digest=self.producer_profile_digest,
                task_result_profile_id=task_result_profile_id,
                result_field_names=result_field_names,
            )
            exchange = self.observation_broker.exchange_authoritative_observation(context.broker_arguments())
            descriptor = exchange.observation_fd
            if descriptor is None:
                raise LocalLauncherFailure("task_authoritative_observation_descriptor_invalid")
            try:
                _require_response_identity_v1(exchange.result, context=context)
                raw = _read_sealed_observation_v1(descriptor)
                result_fields, persistence = context.parse_record(raw)
                record_digest = _record_digest_v1(raw)
                if exchange.result.get("record_digest") != record_digest:
                    raise LocalLauncherFailure("task_authoritative_observation_identity_mismatch")
            finally:
                # ACK 只确认 SCM_RIGHTS 的所有权已经消费，不代表业务记录通过。
                # 因此收到 FD 后所有成功/拒绝分支都必须先关闭再恰好确认一次。
                close_failed = False
                try:
                    os.close(descriptor)
                except OSError:
                    close_failed = True
                try:
                    self.observation_broker.acknowledge_authoritative_observation()
                except (LocalLauncherFailure, OSError, RuntimeError, TypeError, ValueError):
                    raise LocalLauncherFailure("task_authoritative_observation_ack_failed") from None
                if close_failed:
                    raise LocalLauncherFailure("task_authoritative_observation_descriptor_close_failed")
            return AuthoritativeTaskObservationV1(
                outbox_ref=task.outbox_ref,
                operation_ref=task.operation_ref,
                task_code=task.task_type.value,
                task_result_profile_id=task_result_profile_id,
                result_fields=result_fields,
                verified_persistence_bytes=persistence,
            )
        except (KnowledgeContractError, LocalLauncherFailure, OSError, TypeError, ValueError):
            raise TaskObservationContractError("producer_result_observation_invalid") from None


def _require_response_identity_v1(
    result: Mapping[str, object],
    *,
    context: OneShotTaskObservationContextV1,
) -> None:
    """响应 JSON 只回显请求身份和 memfd record 摘要，不承载业务结果。"""

    expected = context.broker_arguments()
    if set(result) != _RESPONSE_IDENTITY_FIELDS or type(result.get("attempt_count")) is not int:
        raise LocalLauncherFailure("task_authoritative_observation_identity_mismatch")
    if any(result.get(field_name) != value for field_name, value in expected.items()):
        raise LocalLauncherFailure("task_authoritative_observation_identity_mismatch")
    record_digest = result.get("record_digest")
    if not isinstance(record_digest, str) or not record_digest.startswith("sha256:"):
        raise LocalLauncherFailure("task_authoritative_observation_identity_mismatch")


def _read_sealed_observation_v1(descriptor: int) -> bytes:
    """稳定读取无路径、不可写、四 seal 的单个 memfd。"""

    if os.name != "posix":
        raise OSError("sealed observation platform")
    required_seals = fcntl.F_SEAL_SEAL | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_WRITE
    access_mode = fcntl.fcntl(descriptor, fcntl.F_GETFL) & os.O_ACCMODE
    before = os.fstat(descriptor)
    if (
        access_mode != os.O_RDONLY
        or not stat.S_ISREG(before.st_mode)
        or before.st_nlink != 0
        or not 0 < before.st_size <= _MAXIMUM_OBSERVATION_BYTES
        or fcntl.fcntl(descriptor, fcntl.F_GET_SEALS) != required_seals
    ):
        raise OSError("sealed observation identity")
    chunks: list[bytes] = []
    offset = 0
    while offset < before.st_size:
        chunk = os.pread(descriptor, min(65_536, before.st_size - offset), offset)
        if not chunk:
            raise OSError("sealed observation short read")
        chunks.append(chunk)
        offset += len(chunk)
    if not same_file_snapshot_v1(before, os.fstat(descriptor)):
        raise OSError("sealed observation changed")
    return b"".join(chunks)


def _record_digest_v1(raw: bytes) -> str:
    """从已由 context 完整验证的规范记录读取回显摘要。"""

    value = decode_canonical_json_object_v1(raw, field_name="one-shot authoritative observation")
    digest = value.get("record_digest")
    if not isinstance(digest, str):
        raise KnowledgeContractError("one-shot observation record_digest 缺失")
    return digest


__all__ = ["BrokeredTaskObservationV1"]
