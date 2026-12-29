"""把 broker 只读结果 FD 交给唯一任务核验器，并绑定任务 profile 登记的 readback adapter。"""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING or os.name == "posix":
    import fcntl

from agent_contracts.knowledge.primitives import KnowledgeContractError
from host_filesystem.file_identity import same_file_snapshot_v1
from knowledge_base.adapters.execution.one_shot_observation import (
    BrokeredTaskObservationV1,
)
from knowledge_base.application.control.producer_result_verification import (
    ProducerResultVerificationError,
    verify_producer_result_record_v1,
)
from knowledge_base.domain.execution.local_launcher import (
    LocalLauncherFailure,
    OneShotProducerResultStateV1,
    OneShotRuntimeObservationV1,
    OneShotTaskInputV1,
    one_shot_readback_is_ready_v1,
)
from knowledge_base.domain.execution.task_result import require_producer_result_profile_v1
from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
from knowledge_base.domain.governance.outbox import (
    OutboxTaskCompletionV1,
    OutboxTaskTypeV1,
    OutboxTaskV1,
)
from knowledge_base.ports.one_shot_observation import (
    ContextualTaskObservationPortV1,
)
from knowledge_base.ports.task_observation import (
    AuthoritativeObservationBrokerPortV1,
    IndependentTaskObservationPortV1,
)

_MAX_PRODUCER_RESULT_BYTES: Final[int] = 1_048_576
_READ_CHUNK: Final[int] = 65_536
type _ObservationRegistrationV1 = ContextualTaskObservationPortV1 | IndependentTaskObservationPortV1


def registered_authoritative_observation_ports_v1() -> (
    Mapping[
        OutboxTaskTypeV1,
        ContextualTaskObservationPortV1,
    ]
):
    """返回已实现的外部状态读取适配器；未实现任务继续在领取前失败关闭。

    返回:
        Mapping[OutboxTaskTypeV1, ContextualTaskObservationPortV1]: 按任务类型索引且不可修改的
            外部后置条件读回端口登记。
    """

    return MappingProxyType(
        {
            OutboxTaskTypeV1.QDRANT_CONTROL: BrokeredTaskObservationV1(),
            OutboxTaskTypeV1.DELETION: BrokeredTaskObservationV1(),
            OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH: BrokeredTaskObservationV1(),
            OutboxTaskTypeV1.RELEASE_EVALUATION: BrokeredTaskObservationV1(),
        }
    )


class StableFdOneShotTaskResultConsumerV1:
    """稳定读取唯一 FD，再用任务专属的登记 adapter 执行冻结 verifier。"""

    def __init__(
        self,
        *,
        version_baseline: KnowledgeContractBaselineV1,
        observation_ports: Mapping[OutboxTaskTypeV1, _ObservationRegistrationV1],
    ) -> None:
        """冻结能力表；缺项在数据库领取前按精确 task code 失败关闭。

        参数:
            version_baseline（KnowledgeContractBaselineV1）表示所有 producer 结果必须重新绑定的知识合同基线身份。
            observation_ports（Mapping[OutboxTaskTypeV1, _ObservationRegistrationV1]）表示按任务类型
                显式登记的独立后置条件读回端口。
        """

        if (
            not isinstance(version_baseline, KnowledgeContractBaselineV1)
            or not isinstance(observation_ports, Mapping)
            or any(
                not isinstance(task_type, OutboxTaskTypeV1) or port is None
                for task_type, port in observation_ports.items()
            )
        ):
            raise ValueError("task result consumer 配置无效")
        self._baseline = version_baseline
        self._observation_ports = MappingProxyType(dict(observation_ports))

    def require_capability(self, task_type: OutboxTaskTypeV1) -> None:
        """证明 profile 与 readback adapter 均已由对应任务能力显式登记。

        参数:
            task_type（OutboxTaskTypeV1）表示数据库领取前需要确认完整核验能力的任务类型。
        """

        if not isinstance(task_type, OutboxTaskTypeV1):
            raise LocalLauncherFailure("task_observation_capability_invalid")
        try:
            require_producer_result_profile_v1(task_type)
        except KnowledgeContractError as error:
            raise LocalLauncherFailure(str(error)) from None
        if task_type not in self._observation_ports:
            raise LocalLauncherFailure(f"task_observation_capability_unregistered:{task_type.value}")

    def read_producer_result_record(self, producer_result_fd: int) -> bytes:
        """稳定复制 producer 结果记录；不在本方法关闭调用方持有的 FD。

        参数:
            producer_result_fd（int）表示 broker 交给调用方且仍由调用方负责关闭的只读结果描述符。

        返回:
            bytes: 从同一描述符有界读取且读取前后文件身份未变化的完整结果记录。
        """

        if type(producer_result_fd) is not int or producer_result_fd < 0:
            raise LocalLauncherFailure("producer_result_unreadable_or_invalid")
        return _read_stable_producer_result_fd_v1(producer_result_fd)

    async def consume(
        self,
        task: OutboxTaskV1,
        *,
        task_input: OneShotTaskInputV1,
        observation: OneShotRuntimeObservationV1,
        producer_result_bytes: bytes | None,
        observation_broker: AuthoritativeObservationBrokerPortV1,
    ) -> OutboxTaskCompletionV1:
        """以任务结果副本和独立外部回读确认，访问发布未知结果只允许受控只读恢复。

        参数:
            task（OutboxTaskV1）表示当前已领取并等待结果核验的 outbox 任务。
            task_input（OneShotTaskInputV1）表示实际启动 producer 时使用的密封任务输入。
            observation（OneShotRuntimeObservationV1）表示宿主监督器确认的容器和结果 FD 状态。
            producer_result_bytes（bytes | None）表示已从结果 FD 稳定复制的记录；受控对账可允许缺失，
                应用删除仍要求完整记录。
            observation_broker（AuthoritativeObservationBrokerPortV1）表示执行独立外部状态读回的认证连接。

        返回:
            OutboxTaskCompletionV1: 通过完整身份和外部后置条件核验的完成事实。
        """

        self.require_capability(task.task_type)
        if (observation.input_digest != task_input.input_digest
                or observation.candidate_lock_digest != task_input.candidate_lock_digest
                or observation.version_manifest_digest != task_input.version_manifest_digest):
            raise LocalLauncherFailure("producer_result_task_input_identity_invalid")
        if not one_shot_readback_is_ready_v1(
            lifecycle=observation.container_lifecycle_state, deadline=observation.deadline_state,
            result_state=observation.producer_result_state, reconcile_only=task.reconcile_only,
            task_type=task.task_type,
        ) or (
            observation.producer_result_state is OneShotProducerResultStateV1.PRESENT
            and (not isinstance(producer_result_bytes, bytes) or not producer_result_bytes)
        ) or (
            observation.producer_result_state is OneShotProducerResultStateV1.ABSENT
            and producer_result_bytes is not None
        ):
            raise LocalLauncherFailure("producer_result_unreadable_or_invalid")
        observation_port = self._observation_ports[task.task_type]
        if isinstance(observation_port, ContextualTaskObservationPortV1):
            observation_port = observation_port.bind_context(
                task=task,
                task_input=task_input,
                producer_profile_digest=observation.producer_profile_digest,
                observation_broker=observation_broker,
            )
        try:
            return verify_producer_result_record_v1(
                producer_result_bytes=producer_result_bytes,
                producer_exit_code=observation.exit_code,
                task=task,
                task_input=task_input,
                version_baseline=self._baseline,
                producer_artifact_digest=observation.producer_artifact_digest,
                observation_port=observation_port,
            )
        except ProducerResultVerificationError as error:
            raise LocalLauncherFailure(error.failure_code) from None


def _read_stable_producer_result_fd_v1(descriptor: int) -> bytes:
    """以 `pread` 有界读取 O_RDONLY 普通文件，并复核 inode、大小和 mtime 未变。"""

    if os.name != "posix":
        raise LocalLauncherFailure("producer_result_unreadable_or_invalid")
    try:
        access_mode = fcntl.fcntl(descriptor, fcntl.F_GETFL) & os.O_ACCMODE
        before = os.fstat(descriptor)
        if (
            access_mode != os.O_RDONLY
            or not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or not 0 < before.st_size <= _MAX_PRODUCER_RESULT_BYTES
        ):
            raise OSError("producer result identity")
        chunks: list[bytes] = []
        offset = 0
        while offset < before.st_size:
            chunk = os.pread(descriptor, min(_READ_CHUNK, before.st_size - offset), offset)
            if not chunk:
                raise OSError("producer result short read")
            chunks.append(chunk)
            offset += len(chunk)
        after = os.fstat(descriptor)
        if not same_file_snapshot_v1(before, after):
            raise OSError("producer result changed")
        return b"".join(chunks)
    except OSError:
        raise LocalLauncherFailure("producer_result_unreadable_or_invalid") from None


__all__ = [
    "StableFdOneShotTaskResultConsumerV1",
    "registered_authoritative_observation_ports_v1",
]
