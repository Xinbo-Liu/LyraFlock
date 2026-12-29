"""实现 kbctl 容器侧的一次性任务 broker 客户端运行时。

本模块只把固定 Unix broker、只读任务输入 FD 和独立外部状态读取 consumer 组合为
``OneShotTaskRuntimePort``，供 CLI 调用固定任务流程。宿主适配器及执行生命周期由 broker 服务端负责。
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import stat
from collections.abc import Awaitable, Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Final
from uuid import UUID

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from agent_contracts.observability.phases import observe_runtime_phase_v1
from host_filesystem.file_identity import is_host_absolute_path_v1
from knowledge_base.adapters.execution.one_shot_observation import _read_sealed_observation_v1
from knowledge_base.adapters.governance.application_interruption import (
    require_application_interruption_v1,
    verify_one_shot_terminal_task_v1,
)
from knowledge_base.domain.execution.local_launcher import (
    LocalLauncherContractError,
    LocalLauncherFailure,
    OneShotBrokerActionV1,
    OneShotBrokerRequestV1,
    OneShotContainerLifecycleV1,
    OneShotDeadlineStateV1,
    OneShotDispatchModeV1,
    OneShotPreflightResultV1,
    OneShotProducerResultStateV1,
    OneShotRuntimeObservationV1,
    OneShotTaskInputV1,
    one_shot_readback_is_ready_v1,
    parse_one_shot_task_input_v1,
)
from knowledge_base.domain.execution.task_diagnostic import (
    TASK_DIAGNOSTIC_TYPES_V1,
    TaskDiagnosticRequestV1,
    require_task_diagnostic_observation_v1,
)
from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
from knowledge_base.domain.governance.cas_reclaim import CasProducerIdentityV1, CasReclaimTerminalInspectionV1
from knowledge_base.domain.governance.deletion import BuildRetirementObservationV1
from knowledge_base.domain.governance.deletion_claim import DeletionClaimInspectionV1
from knowledge_base.domain.governance.outbox import (
    OutboxTaskCompletionV1,
    OutboxTaskStateV1,
    OutboxTaskTypeV1,
    OutboxTaskV1,
)
from knowledge_base.ports.local_launcher import (
    OneShotBrokerClientTransportPort,
    OneShotTaskResultConsumerPort,
)
from knowledge_base.ports.outbox import OneShotTaskPreflightV1, TaskDiagnosticPreflightV1
from knowledge_base.ports.task_observation import AuthoritativeObservationExchangeV1

# kbctl 已挂载当前服务身份所有的 0700 /tmp；每次输入仍在 outbox 独占子目录中 create-new。
_TASK_INPUT_CLIENT_ROOT: Final[Path] = Path("/tmp")


@dataclass(slots=True)
class _ClientBrokerTicketV1:
    """容器进程内把公开 preflight DTO 绑定到 root 返回的不可见 ticket。"""

    preflight: OneShotTaskPreflightV1
    broker_result: OneShotPreflightResultV1
    bound_launcher_invocation_ref: str | None = None
    diagnostic_preflight: TaskDiagnosticPreflightV1 | None = None
    deletion_claim: DeletionClaimInspectionV1 | None = None
    task_residual: OneShotTaskInputV1 | None = None


@dataclass(frozen=True, slots=True)
class _ClientObservationV1:
    """保存一次已验真的观察及该次 exchange 唯一拥有的 producer 结果 FD。"""

    observation: OneShotRuntimeObservationV1
    producer_result_fd: int | None


class PosixOneShotTaskRuntimeV1:
    """以固定 Unix broker、只读 FD 和独立结果核验器实现一次性任务端口。"""

    def __init__(
        self,
        *,
        transport: OneShotBrokerClientTransportPort,
        result_consumer: OneShotTaskResultConsumerPort,
        baseline: KnowledgeContractBaselineV1,
        launcher_invocation_ref: str,
        input_root: Path = _TASK_INPUT_CLIENT_ROOT,
        sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """绑定 launcher context 与基线；调用方不能传 producer、socket 或宿主路径。

        参数:
            transport（OneShotBrokerClientTransportPort）表示当前 invocation 唯一的已认证 Unix broker 连接。
            result_consumer（OneShotTaskResultConsumerPort）表示复制生产者记录并独立核验外部状态的端口。
            baseline（KnowledgeContractBaselineV1）表示与 launcher 上下文精确绑定的当前知识合同基线。
            launcher_invocation_ref（str）表示宿主为本次 kbctl 启动生成的 UUIDv7 调用引用。
            input_root（Path）表示容器内暂存只读任务输入文件的固定绝对私有根。
            sleeper（Callable[[float], Awaitable[None]]）表示等待下一次权威观察的异步计时函数。
        """

        if not isinstance(input_root, Path) or not is_host_absolute_path_v1(input_root):
            raise ValueError("task input root 必须为绝对 Path")
        if not isinstance(baseline, KnowledgeContractBaselineV1):
            raise ValueError("broker baseline 无效")
        try:
            parsed_invocation_ref = UUID(launcher_invocation_ref)
        except (AttributeError, ValueError):
            raise ValueError("launcher invocation ref 无效") from None
        if parsed_invocation_ref.version != 7 or str(parsed_invocation_ref) != launcher_invocation_ref:
            raise ValueError("launcher invocation ref 无效")
        self._transport = transport
        self._result_consumer = result_consumer
        self._baseline = baseline
        self._launcher_invocation_ref = launcher_invocation_ref
        self._input_root = input_root
        self._sleeper = sleeper
        self._next_sequence = 1
        self._tickets: dict[int, _ClientBrokerTicketV1] = {}

    async def require_profile(
        self,
        task_type: OutboxTaskTypeV1,
        *,
        reconcile_only: bool,
    ) -> OneShotTaskPreflightV1:
        """在数据库领取前向 root broker 请求一次性 profile ticket。

        参数:
            task_type（OutboxTaskTypeV1）表示数据库待办登记的唯一生产者任务类型。
            reconcile_only（bool）表示本票据只观察既有实例还是允许启动一个新实例。

        返回:
            OneShotTaskPreflightV1: 与 broker 序号、运行期限及可选宿主时钟锚点绑定的预检票据。
        """

        if not isinstance(task_type, OutboxTaskTypeV1) or type(reconcile_only) is not bool:
            raise LocalLauncherFailure("task_profile_unavailable")
        _require_task_input_root_v1(self._input_root)
        self._result_consumer.require_capability(task_type)
        dispatch_mode = OneShotDispatchModeV1.RECONCILE_ONLY if reconcile_only else OneShotDispatchModeV1.LAUNCH_ONCE
        request = self._new_request_v1(
            OneShotBrokerActionV1.PREFLIGHT,
            {"dispatch_mode": dispatch_mode.value, "task_code": task_type.value},
        )
        exchange = self._transport.exchange(request)
        result = parse_one_shot_preflight_result_v1(exchange.result)
        if exchange.response_descriptor_fd is not None:
            os.close(exchange.response_descriptor_fd)
            raise LocalLauncherFailure("broker_descriptor_count_invalid")
        if not (
            result.task_code == task_type.value
            and result.dispatch_mode is dispatch_mode
            and result.next_sequence == request.sequence + 1
            and hmac.compare_digest(result.candidate_lock_digest, self._baseline.candidate_lock_digest)
            and hmac.compare_digest(result.version_manifest_digest, self._baseline.version_manifest_digest)
        ):
            raise LocalLauncherFailure("broker_preflight_identity_invalid")
        self._next_sequence = result.next_sequence
        preflight = OneShotTaskPreflightV1(
            task_type=task_type,
            reconcile_only=reconcile_only,
            sequence=result.next_sequence,
            profile_runtime_seconds=result.profile_runtime_seconds,
            host_boot_id=result.host_boot_id,
            preclaim_boottime_ns=result.preclaim_boottime_ns,
            profile_deadline_boottime_ns=result.profile_deadline_boottime_ns,
        )
        state = _ClientBrokerTicketV1(preflight=preflight, broker_result=result)
        self._tickets[id(preflight)] = state
        return preflight

    async def inspect_task_residual(self, *, preflight: OneShotTaskPreflightV1) -> OneShotTaskInputV1 | None:
        """读取原任务残留中的密封输入；宿主观察不代表 PostgreSQL 已采用终态。

        参数:
            preflight（OneShotTaskPreflightV1）表示当前任务类型尚未绑定原运行锚点的只读票据。

        返回:
            OneShotTaskInputV1 | None: 宿主按同一任务配置核验的原输入；无匹配残留时为空。
        """
        state = self._require_client_ticket_v1(preflight)
        if (not preflight.reconcile_only
                or preflight.runtime_anchors_bound or state.task_residual is not None):
            raise LocalLauncherFailure("one_shot_residual_ticket_invalid")
        request = self._new_request_v1(OneShotBrokerActionV1.INSPECT_TASK_RESIDUAL, {
            "dispatch_ticket": state.broker_result.dispatch_ticket,
        })
        exchange = self._transport.exchange(request)
        self._advance_sequence_v1(request)
        descriptor = exchange.response_descriptor_fd
        try:
            if exchange.result == {"present": False} and descriptor is None:
                return None
            if (descriptor is None or set(exchange.result) != {"present", "input_digest"}
                    or exchange.result["present"] is not True):
                raise LocalLauncherFailure("one_shot_residual_response_invalid")
            original = parse_one_shot_task_input_v1(_read_sealed_observation_v1(descriptor))
            if (original.task_code != preflight.task_type.value
                    or original.input_digest != exchange.result["input_digest"]):
                raise LocalLauncherFailure("one_shot_residual_identity_invalid")
            state.task_residual = original
            return original
        finally:
            self._release_producer_result_v1(descriptor)

    async def require_cas_producer_absent(self, producer: CasProducerIdentityV1) -> str | None:
        """请求宿主精确只读核原父缺席，完整响应才授权原发布组结清。"""
        request = self._new_request_v1(
            OneShotBrokerActionV1.VERIFY_CAS_PRODUCER_ABSENCE, {"inspection": producer.to_object()}
        )
        exchange = self._transport.exchange(request, input_fd=None)
        self._advance_sequence_v1(request)
        if exchange.response_descriptor_fd is not None:
            os.close(exchange.response_descriptor_fd)
            raise LocalLauncherFailure("broker_descriptor_count_invalid")
        if exchange.result == {"absence_digest": None}:
            return None
        if exchange.result != {"absence_digest": producer.absence_digest}:
            raise LocalLauncherFailure("cas_producer_absence_identity_mismatch")
        return producer.absence_digest

    async def verify_completed_cas_reclaim_absent(self, inspection: CasReclaimTerminalInspectionV1) -> bool:
        """采用后冷重启只发送原 PG 身份，不重领、创建票据或等待成功年龄。"""
        request = self._new_request_v1(
            OneShotBrokerActionV1.VERIFY_COMPLETED_CAS_RECLAIM, {"inspection": inspection.to_object()}
        )
        exchange = self._transport.exchange(request, input_fd=None)
        self._advance_sequence_v1(request)
        if exchange.response_descriptor_fd is not None:
            os.close(exchange.response_descriptor_fd)
            raise LocalLauncherFailure("broker_descriptor_count_invalid")
        if type(exchange.result.get("absent")) is not bool or exchange.result != {
            "outbox_ref": inspection.outbox_ref,
            "token": inspection.slot.token,
            "generation": inspection.slot.generation,
            "absent": exchange.result.get("absent"),
        }:
            raise LocalLauncherFailure("cas_terminal_absence_identity_mismatch")
        return exchange.result["absent"] is True

    async def verify_deletion_claim(self, task: OutboxTaskV1, *, preflight: OneShotTaskPreflightV1) -> None:
        """在原数据库行锁内传递候选 FD，宿主只读验证并绑定稍后的单次启动。

        参数:
            task（OutboxTaskV1）表示 inspect_next 返回的原 pending/failed 候选。
            preflight（OneShotTaskPreflightV1）表示本次普通启动票据。
        """
        state = self._require_client_ticket_v1(preflight)
        if preflight.reconcile_only or state.deletion_claim is not None or task.task_type is not preflight.task_type:
            raise LocalLauncherFailure("deletion_claim_ticket_invalid")
        inspection = DeletionClaimInspectionV1.from_task(task)
        descriptor, path, directory = _stage_task_input_descriptor_v1(inspection, input_root=self._input_root)
        try:
            request = self._new_request_v1(OneShotBrokerActionV1.VERIFY_DELETION_CLAIM, {
                "attempt_count": inspection.attempt_count,
                "dispatch_ticket": state.broker_result.dispatch_ticket,
                "outbox_ref": inspection.outbox_ref, "operation_ref": inspection.operation_ref,
                "input_digest": inspection.input_digest,
            })
            exchange = self._transport.exchange(request, input_fd=descriptor)
            self._advance_sequence_v1(request)
            if exchange.response_descriptor_fd is not None:
                os.close(exchange.response_descriptor_fd)
                raise LocalLauncherFailure("broker_descriptor_count_invalid")
            if exchange.result != {"input_digest": inspection.input_digest}:
                raise LocalLauncherFailure("deletion_claim_observation_mismatch")
            state.deletion_claim = inspection
        finally:
            os.close(descriptor)
            _cleanup_task_input_descriptor_v1(path, directory)

    async def bind_reconcile_candidate(
        self,
        task: OutboxTaskV1,
        *,
        preflight: OneShotTaskPreflightV1,
    ) -> OneShotTaskPreflightV1 | TaskDiagnosticPreflightV1 | None:
        """在数据库行锁内首次观察旧实例。

        旧实例恢复 host_boot_id、preclaim_boottime_ns、profile_deadline_boottime_ns 原值并核截止；
        已登记任务确证原 producer 缺失时另绑固定诊断票据，保留原记录但不制造旧锚点。

        参数:
            task（OutboxTaskV1）表示在数据库行锁内检查到的运行中或结果未知任务。
            preflight（OneShotTaskPreflightV1）表示尚未绑定旧宿主时钟锚点的只读对账票据。

        返回:
            OneShotTaskPreflightV1 | TaskDiagnosticPreflightV1 | None: 原实例或独立诊断票据；尚未终止且未到期则不领取。
        """

        state = self._require_client_ticket_v1(preflight)
        if not preflight.reconcile_only or preflight.runtime_anchors_bound:
            raise LocalLauncherFailure("broker_reconcile_ticket_invalid")
        if task.task_type in TASK_DIAGNOSTIC_TYPES_V1:
            diagnostic = TaskDiagnosticRequestV1.from_task(task)
            descriptor, path, directory = _stage_task_input_descriptor_v1(diagnostic, input_root=self._input_root)
            try:
                request = self._new_request_v1(
                    OneShotBrokerActionV1.BIND_TASK_RECONCILE,
                    {
                        "attempt_count": task.attempt_count,
                        "dispatch_ticket": state.broker_result.dispatch_ticket,
                        "outbox_ref": task.outbox_ref,
                        "operation_ref": task.operation_ref,
                        "input_digest": diagnostic.input_digest,
                    },
                )
                exchange = self._transport.exchange(request, input_fd=descriptor)
                self._advance_sequence_v1(request)
            except LocalLauncherFailure as error:
                if error.failure_code == "broker_reconcile_deadline_not_reached":
                    return None
                raise
            finally:
                os.close(descriptor)
                _cleanup_task_input_descriptor_v1(path, directory)
            if exchange.result == {"diagnostic_ready": True, "input_digest": diagnostic.input_digest}:
                if exchange.response_descriptor_fd is not None:
                    self._release_producer_result_v1(exchange.response_descriptor_fd)
                    raise LocalLauncherFailure("broker_descriptor_count_invalid")
                bound_diagnostic = TaskDiagnosticPreflightV1(preflight, diagnostic)
                state.diagnostic_preflight = bound_diagnostic
                return bound_diagnostic
            try:
                observation, recovered = _parse_observation_result_v1(exchange.result)
                self._validate_client_observation_v1(
                    task, state=state, observation=observation, recovered_launcher_invocation_ref=recovered
                )
                observed = _ClientObservationV1(observation, exchange.response_descriptor_fd)
            except BaseException:
                self._release_producer_result_v1(exchange.response_descriptor_fd)
                raise
        else:
            observed = await self._observe_v1(task, state=state)
        self._release_producer_result_v1(observed.producer_result_fd)
        observation = observed.observation
        if task.database_claimed_at is None or observation.database_claimed_at != task.database_claimed_at:
            raise LocalLauncherFailure("broker_task_input_identity_mismatch")
        if observation.deadline_state is OneShotDeadlineStateV1.BEFORE_DEADLINE:
            if not one_shot_readback_is_ready_v1(
                lifecycle=observation.container_lifecycle_state, deadline=observation.deadline_state,
                result_state=observation.producer_result_state, reconcile_only=True, task_type=task.task_type,
            ):
                return None
            # 已退出的原任务或经宿主核定未启动的原评测可读回，无需空等完整预算。
        elif observation.deadline_state is not OneShotDeadlineStateV1.REACHED:
            raise LocalLauncherFailure("broker_reconcile_deadline_not_reached")
        bound = OneShotTaskPreflightV1(
            task_type=preflight.task_type,
            reconcile_only=True,
            sequence=preflight.sequence,
            profile_runtime_seconds=preflight.profile_runtime_seconds,
            host_boot_id=observation.host_boot_id,
            preclaim_boottime_ns=observation.preclaim_boottime_ns,
            profile_deadline_boottime_ns=observation.profile_deadline_boottime_ns,
        )
        del self._tickets[id(preflight)]
        state.preflight = bound
        self._tickets[id(bound)] = state
        return bound

    async def execute(
        self,
        task: OutboxTaskV1,
        *,
        preflight: OneShotTaskPreflightV1,
    ) -> OutboxTaskCompletionV1:
        """普通领取只 launch 一次，随后观察并由独立 consumer 决定业务结果。

        参数:
            task（OutboxTaskV1）表示数据库刚领取且允许启动一次生产者的运行任务。
            preflight（OneShotTaskPreflightV1）表示启动前取得并绑定宿主时钟锚点的 broker 票据。

        返回:
            OutboxTaskCompletionV1: 生产者终态记录与独立外部观察共同决定的完成建议。
        """

        state = self._require_client_ticket_v1(preflight)
        if preflight.reconcile_only or not preflight.runtime_anchors_bound or task.reconcile_only:
            raise LocalLauncherFailure("broker_launch_forbidden")
        if task.task_type in {OutboxTaskTypeV1.DELETION, OutboxTaskTypeV1.QDRANT_CONTROL}:
            if state.deletion_claim is None:
                raise LocalLauncherFailure("deletion_claim_not_verified")
            state.deletion_claim.require_claimed_task(task)
        task_input = _build_task_input_v1(task, preflight=preflight, baseline=self._baseline)
        descriptor, input_path, input_directory = _stage_task_input_descriptor_v1(
            task_input,
            input_root=self._input_root,
        )
        try:
            request = self._new_request_v1(
                OneShotBrokerActionV1.LAUNCH,
                {
                    "attempt_count": task.attempt_count,
                    "dispatch_ticket": state.broker_result.dispatch_ticket,
                    "input_digest": task_input.input_digest,
                    "operation_ref": task.operation_ref,
                    "outbox_ref": task.outbox_ref,
                },
            )
            exchange = self._transport.exchange(request, input_fd=descriptor)
            self._advance_sequence_v1(request)
            if exchange.response_descriptor_fd is not None:
                os.close(exchange.response_descriptor_fd)
                raise LocalLauncherFailure("broker_descriptor_count_invalid")
            validate_one_shot_launch_result_v1(exchange.result)
        finally:
            os.close(descriptor)
            _cleanup_task_input_descriptor_v1(input_path, input_directory)
        deletion = task.task_type is OutboxTaskTypeV1.DELETION
        with observe_runtime_phase_v1("cleanup_worker_wait") if deletion else nullcontext():
            observed = await self._observe_until_terminal_v1(task, state=state)
        with observe_runtime_phase_v1("cleanup_verification") if deletion else nullcontext():
            return await self._consume_observation_v1(task, task_input=task_input, observed=observed, state=state)

    async def reconcile(
        self,
        task: OutboxTaskV1,
        *,
        preflight: OneShotTaskPreflightV1 | TaskDiagnosticPreflightV1,
    ) -> OutboxTaskCompletionV1:
        """对账读取已恢复实例或固定独立诊断；不重发 producer，也不制造原运行锚点。

        参数:
            task（OutboxTaskV1）表示数据库重新领取且标记为只读对账的既有任务。
            preflight（OneShotTaskPreflightV1 | TaskDiagnosticPreflightV1）表示原实例或固定诊断票据。

        返回:
            OutboxTaskCompletionV1: 对既有实例观察结果进行独立核验后形成的完成或未知建议。
        """

        if isinstance(preflight, TaskDiagnosticPreflightV1):
            return self._reconcile_task_diagnostic_v1(task, preflight)
        state = self._require_client_ticket_v1(preflight)
        if not preflight.reconcile_only or not preflight.runtime_anchors_bound or not task.reconcile_only:
            raise LocalLauncherFailure("broker_reconcile_ticket_invalid")
        observed = await self._observe_v1(task, state=state)
        # 数据库提供当前原任务业务输入，宿主提供原执行合同与时钟身份；两者必须重建出同一摘要。
        try:
            original_baseline = KnowledgeContractBaselineV1(
                self._baseline.document_version, observed.observation.candidate_lock_digest,
                observed.observation.version_manifest_digest,
            )
            task_input = _build_task_input_v1(task, preflight=preflight, baseline=original_baseline)
            if task_input.input_digest != observed.observation.input_digest:
                raise LocalLauncherFailure("broker_task_input_identity_mismatch")
        except BaseException:
            self._release_producer_result_v1(observed.producer_result_fd)
            raise
        if task.task_type is OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH:
            self._release_producer_result_v1(observed.producer_result_fd)
            return await self._result_consumer.consume(
                task,
                task_input=task_input,
                observation=observed.observation,
                producer_result_bytes=None,
                observation_broker=self,
            )
        return await self._consume_observation_v1(
            task,
            task_input=task_input,
            observed=observed,
            state=state,
        )

    async def finalize_preflight(
        self,
        preflight: OneShotTaskPreflightV1 | TaskDiagnosticPreflightV1,
        *,
        task: OutboxTaskV1 | None,
        result_persisted: bool,
        result_adopted: bool,
    ) -> BuildRetirementObservationV1 | None:
        """仅在数据库已接受并写入验证结束状态后清理证据；未知结果留待后续对账。

        参数:
            preflight（OneShotTaskPreflightV1 | TaskDiagnosticPreflightV1）表示本轮需释放的 broker 票据。
            task（OutboxTaskV1 | None）表示已经领取的任务；未领取到任务时为空。
            result_persisted（bool）表示数据库是否已经持久化本轮完成建议。
            result_adopted（bool）表示数据库是否采纳了可清理生产者证据的确定终态。

        副作用:
            仅对已采纳终态发送精确清理请求，并从进程内票据表移除本次票据。
        """

        if isinstance(preflight, TaskDiagnosticPreflightV1):
            # 新诊断容器由其独立恢复 owner 回收；这里从不发送原 producer cleanup。
            diagnostic_state = self._require_client_ticket_v1(preflight.preflight)
            if diagnostic_state.diagnostic_preflight is not preflight:
                raise LocalLauncherFailure("broker_ticket_invalid")
            self._tickets.pop(id(preflight.preflight), None)
            return None
        state = self._tickets.get(id(preflight))
        if state is None:
            return None
        if result_adopted and (task is None or not result_persisted):
            raise LocalLauncherFailure("broker_cleanup_adoption_invalid")
        if task is None or not result_adopted:
            self._tickets.pop(id(preflight), None)
            return None
        if state.task_residual is not None:
            verify_one_shot_terminal_task_v1(task, state.task_residual)
        request = self._new_request_v1(
            OneShotBrokerActionV1.CLEANUP,
            {
                "attempt_count": task.attempt_count,
                "dispatch_ticket": state.broker_result.dispatch_ticket,
                "outbox_ref": task.outbox_ref,
            },
        )
        exchange = self._transport.exchange(request)
        self._advance_sequence_v1(request)
        if (exchange.response_descriptor_fd is not None or exchange.result.get("cleaned") is not True
                or set(exchange.result) not in ({"cleaned"}, {"cleaned", "retired_build"})):
            if exchange.response_descriptor_fd is not None:
                os.close(exchange.response_descriptor_fd)
            raise LocalLauncherFailure("broker_cleanup_failed")
        self._tickets.pop(id(preflight), None)
        if "retired_build" not in exchange.result:
            return None
        observed = BuildRetirementObservationV1.from_object(exchange.result["retired_build"])
        payload = task.payload_object()
        if (task.task_type is not OutboxTaskTypeV1.QDRANT_CONTROL or observed.operation_ref != task.operation_ref
                or observed.revoke_ref != task.outbox_ref or observed.attempt_ref != payload.get("attempt_ref")
                or observed.writer_ref != payload.get("writer_credential_ref")
                or payload.get("action_code") != "writer_credential_revoke"
                or payload.get("terminal_reason_code") != "successful_index_finalization"):
            raise LocalLauncherFailure("build_retirement_identity_invalid")
        return observed

    def _reconcile_task_diagnostic_v1(
        self,
        task: OutboxTaskV1,
        preflight: TaskDiagnosticPreflightV1,
    ) -> OutboxTaskCompletionV1:
        """对已提交的原对账领取做独立诊断，不构造旧运行输入或 producer 结果。"""
        state = self._require_client_ticket_v1(preflight.preflight)
        if (
            state.diagnostic_preflight is not preflight
            or not task.reconcile_only
            or TaskDiagnosticRequestV1.from_task(task) != preflight.request
        ):
            raise LocalLauncherFailure("task_diagnostic_claim_mismatch")
        request = self._new_request_v1(
            OneShotBrokerActionV1.DIAGNOSE_TASK,
            {
                "attempt_count": task.attempt_count,
                "dispatch_ticket": state.broker_result.dispatch_ticket,
                "outbox_ref": task.outbox_ref,
                "operation_ref": task.operation_ref,
                "input_digest": preflight.request.input_digest,
            },
        )
        exchange = self._transport.exchange(request)
        try:
            self._advance_sequence_v1(request)
            if exchange.response_descriptor_fd is None or set(exchange.result) != {
                "diagnostic_identity",
                "record_digest",
            }:
                raise LocalLauncherFailure("task_diagnostic_result_invalid")
            raw = _read_sealed_observation_v1(exchange.response_descriptor_fd)
            if exchange.result["record_digest"] != "sha256:" + sha256(raw).hexdigest():
                raise LocalLauncherFailure("task_diagnostic_result_mismatch")
            identity = exchange.result["diagnostic_identity"]
            if not isinstance(identity, Mapping):
                raise LocalLauncherFailure("task_diagnostic_result_invalid")
            result = require_task_diagnostic_observation_v1(raw, request=preflight.request, identity=identity)
        finally:
            self._release_producer_result_v1(exchange.response_descriptor_fd)
        if result is None:
            return OutboxTaskCompletionV1.effect_absent(result_digest=sha256(raw).digest())
        if task.task_type is OutboxTaskTypeV1.QDRANT_CONTROL:
            return OutboxTaskCompletionV1.still_unknown()
        return OutboxTaskCompletionV1(
            terminal_state=OutboxTaskStateV1.SUCCEEDED,
            external_result_digest=sha256(canonical_json_bytes_v1(result)).digest(),
            verified_result=result,
        )

    async def _observe_until_terminal_v1(
        self,
        task: OutboxTaskV1,
        *,
        state: _ClientBrokerTicketV1,
    ) -> _ClientObservationV1:
        """沿原截止等待执行和回执；评测宿主在容器退出、资源关闭后才发布结果。"""

        short_file = (task.task_type is OutboxTaskTypeV1.DELETION and task.payload_object().get("target_kind")
                      in {"source_cas", "canonical_content", "evidence_content"})
        delay = 0.1 if short_file else 1.0
        while True:
            observed = await self._observe_v1(task, state=state)
            observation = observed.observation
            awaiting_host_receipt = (
                task.task_type is OutboxTaskTypeV1.RELEASE_EVALUATION
                and observation.container_lifecycle_state is OneShotContainerLifecycleV1.EXITED
                and observation.producer_result_state is OneShotProducerResultStateV1.ABSENT
            )
            if (observation.container_lifecycle_state not in {
                OneShotContainerLifecycleV1.CREATED,
                OneShotContainerLifecycleV1.RUNNING,
            } and not awaiting_host_receipt) or observation.deadline_state in {
                OneShotDeadlineStateV1.REACHED,
                OneShotDeadlineStateV1.CROSS_BOOT_UNVERIFIABLE,
            }:
                return observed
            if (task.task_type is OutboxTaskTypeV1.RELEASE_EVALUATION
                    and observation.container_lifecycle_state is OneShotContainerLifecycleV1.CREATED
                    and observation.producer_result_state is OneShotProducerResultStateV1.PRESENT):
                return observed
            self._release_producer_result_v1(observed.producer_result_fd)
            await self._sleeper(delay)
            delay = min(1.0, delay * 2)

    async def _observe_v1(
        self,
        task: OutboxTaskV1,
        *,
        state: _ClientBrokerTicketV1,
    ) -> _ClientObservationV1:
        """读取并验真一次非业务观察；调用方取得可选 producer 结果 FD 的唯一所有权。"""

        request = self._new_request_v1(
            OneShotBrokerActionV1.OBSERVE,
            {
                "attempt_count": task.attempt_count,
                "dispatch_ticket": state.broker_result.dispatch_ticket,
                "outbox_ref": task.outbox_ref,
            },
        )
        exchange = self._transport.exchange(request)
        try:
            self._advance_sequence_v1(request)
            observation, recovered_launcher = _parse_observation_result_v1(exchange.result)
            self._validate_client_observation_v1(
                task,
                state=state,
                observation=observation,
                recovered_launcher_invocation_ref=recovered_launcher,
            )
            return _ClientObservationV1(
                observation=observation,
                producer_result_fd=exchange.response_descriptor_fd,
            )
        except BaseException:
            self._release_producer_result_v1(exchange.response_descriptor_fd)
            raise

    async def _consume_observation_v1(
        self,
        task: OutboxTaskV1,
        *,
        task_input: OneShotTaskInputV1,
        observed: _ClientObservationV1,
        state: _ClientBrokerTicketV1,
    ) -> OutboxTaskCompletionV1:
        """稳定复制并确认 producer 结果记录 FD，之后才允许独立外部状态读回。"""

        current = observed.observation
        producer_result_fd = observed.producer_result_fd
        if (task.task_type is OutboxTaskTypeV1.DELETION
                and task_input.task_input_object().get("target_kind") in {"cache", "grounded_answer"}
                and "server_governance_context" in task_input.task_input_object()
                and (current.deadline_state is OneShotDeadlineStateV1.REACHED
                     or current.container_lifecycle_state is OneShotContainerLifecycleV1.EXITED
                     and type(current.exit_code) is int and current.exit_code != 0)):
            self._release_producer_result_v1(producer_result_fd)
            return self._observe_application_interruption_v1(task_input, state=state)
        result_is_readable = (
            current.producer_result_state is OneShotProducerResultStateV1.PRESENT
            and one_shot_readback_is_ready_v1(
                lifecycle=current.container_lifecycle_state, deadline=current.deadline_state,
                result_state=current.producer_result_state, reconcile_only=task.reconcile_only,
                task_type=task.task_type,
            )
        )
        if result_is_readable is not (producer_result_fd is not None):
            self._release_producer_result_v1(producer_result_fd)
            raise LocalLauncherFailure("broker_producer_result_state_mismatch")
        producer_result_bytes = None
        if producer_result_fd is not None:
            try:
                producer_result_bytes = self._result_consumer.read_producer_result_record(producer_result_fd)
            finally:
                self._release_producer_result_v1(producer_result_fd)
        return await self._result_consumer.consume(
            task,
            task_input=task_input,
            observation=current,
            producer_result_bytes=producer_result_bytes,
            observation_broker=self,
        )

    def _observe_application_interruption_v1(
        self, original: OneShotTaskInputV1, *, state: _ClientBrokerTicketV1,
    ) -> OutboxTaskCompletionV1:
        """读取原执行者终止及原应用身份与状态，只有确定终止才提出未完成的可重试失败。"""
        request = self._new_request_v1(OneShotBrokerActionV1.OBSERVE_APPLICATION_INTERRUPTION, {
            "dispatch_ticket": state.broker_result.dispatch_ticket,
            "outbox_ref": original.outbox_ref, "attempt_count": original.attempt_count,
        })
        exchange = self._transport.exchange(request)
        self._advance_sequence_v1(request)
        descriptor = exchange.response_descriptor_fd
        try:
            if exchange.result == {"termination_verified": False} and descriptor is None:
                return OutboxTaskCompletionV1.still_unknown()
            if (descriptor is None or set(exchange.result) != {"termination_verified", "record_digest"}
                    or exchange.result["termination_verified"] is not True):
                raise LocalLauncherFailure("application_termination_response_invalid")
            raw = _read_sealed_observation_v1(descriptor)
            value = json.loads(raw)
            if (not isinstance(value, dict) or canonical_json_bytes_v1(value) != raw
                    or exchange.result["record_digest"] != "sha256:" + sha256(raw).hexdigest()):
                raise LocalLauncherFailure("application_termination_response_invalid")
            require_application_interruption_v1(value, original)
            return OutboxTaskCompletionV1(
                terminal_state=OutboxTaskStateV1.FAILED, external_result_digest=sha256(raw).digest(),
                verified_result=value,
            )
        finally:
            self._release_producer_result_v1(descriptor)

    def exchange_authoritative_observation(
        self,
        arguments: Mapping[str, object],
    ) -> AuthoritativeObservationExchangeV1:
        """用当前连接下一序号请求独立读回，不创建第二 socket 或并行连接。

        参数:
            arguments（Mapping[str, object]）表示具体权威观察适配器登记的固定身份字段。

        返回:
            AuthoritativeObservationExchangeV1: 规范观察结果及由当前调用唯一拥有的只读观察 FD。
        """

        request = self._new_request_v1(
            OneShotBrokerActionV1.AUTHORITATIVE_OBSERVE,
            arguments,
        )
        exchange = self._transport.exchange(request)
        try:
            self._advance_sequence_v1(request)
        except BaseException:
            self._release_producer_result_v1(exchange.response_descriptor_fd)
            raise
        return AuthoritativeObservationExchangeV1(
            result=exchange.result,
            observation_fd=exchange.response_descriptor_fd,
        )

    def acknowledge_authoritative_observation(self) -> None:
        """把 sealed observation 的消费确认发送到同一已认证连接。"""

        self._transport.acknowledge_response_descriptor()

    def _release_producer_result_v1(self, producer_result_fd: int | None) -> None:
        """关闭一次 exchange 转交的结果 FD，并只在实际收到 FD 时确认消费。"""

        if producer_result_fd is None:
            return
        try:
            os.close(producer_result_fd)
        finally:
            self._transport.acknowledge_response_descriptor()

    def _validate_client_observation_v1(
        self,
        task: OutboxTaskV1,
        *,
        state: _ClientBrokerTicketV1,
        observation: OneShotRuntimeObservationV1,
        recovered_launcher_invocation_ref: str,
    ) -> None:
        """把 root 观察重绑到任务、冻结 profile、唯一 launcher，以及
        host_boot_id、preclaim_boottime_ns、profile_deadline_boottime_ns 原值。
        """

        preflight = state.preflight
        if not (
            task.database_claimed_at is not None
            and observation.task_code == task.task_type.value == preflight.task_type.value
            and observation.outbox_ref == task.outbox_ref
            and observation.attempt_count == task.attempt_count
            and observation.database_claimed_at == task.database_claimed_at
            and hmac.compare_digest(
                observation.producer_artifact_digest,
                state.broker_result.producer_artifact_digest,
            )
            and hmac.compare_digest(
                observation.producer_profile_digest,
                state.broker_result.producer_profile_digest,
            )
        ):
            raise LocalLauncherFailure("broker_observation_identity_mismatch")
        if preflight.runtime_anchors_bound and (
            observation.host_boot_id != preflight.host_boot_id
            or observation.preclaim_boottime_ns != preflight.preclaim_boottime_ns
            or observation.profile_deadline_boottime_ns != preflight.profile_deadline_boottime_ns
        ):
            raise LocalLauncherFailure("broker_observation_anchor_mismatch")
        bound_launcher = state.bound_launcher_invocation_ref
        if bound_launcher is None:
            if not preflight.reconcile_only and recovered_launcher_invocation_ref != self._launcher_invocation_ref:
                raise LocalLauncherFailure("broker_launcher_identity_mismatch")
            state.bound_launcher_invocation_ref = recovered_launcher_invocation_ref
        elif recovered_launcher_invocation_ref != bound_launcher:
            raise LocalLauncherFailure("broker_launcher_identity_mismatch")

    def _new_request_v1(
        self,
        action: OneShotBrokerActionV1,
        arguments: Mapping[str, object],
    ) -> OneShotBrokerRequestV1:
        """用当前连接唯一递增序号构造规范请求。"""

        return OneShotBrokerRequestV1(
            launcher_invocation_ref=self._launcher_invocation_ref,
            sequence=self._next_sequence,
            action_code=action,
            arguments=arguments,
        )

    def _advance_sequence_v1(self, request: OneShotBrokerRequestV1) -> None:
        """成功响应后推进一次序号，失败连接由 transport 关闭。"""

        if request.sequence != self._next_sequence:
            raise LocalLauncherFailure("broker_request_replayed_or_out_of_order")
        self._next_sequence += 1

    def _require_client_ticket_v1(self, preflight: OneShotTaskPreflightV1) -> _ClientBrokerTicketV1:
        """只接受由本 runtime 返回的同对象 ticket，不接受字段复制伪造。"""

        state = self._tickets.get(id(preflight))
        if state is None or state.preflight is not preflight:
            raise LocalLauncherFailure("broker_ticket_invalid")
        return state


def parse_one_shot_preflight_result_v1(result: Mapping[str, object]) -> OneShotPreflightResultV1:
    """从 broker 成功响应重建严格 ticket，拒绝未知字段和宽松数值。"""

    fields = {
        "dispatch_ticket",
        "task_code",
        "dispatch_mode",
        "authenticated_peer_pid",
        "next_sequence",
        "producer_artifact_digest",
        "producer_profile_digest",
        "task_result_profile_id",
        "candidate_lock_digest",
        "version_manifest_digest",
        "profile_runtime_seconds",
        "host_boot_id",
        "preclaim_boottime_ns",
        "profile_deadline_boottime_ns",
    }
    if set(result) != fields:
        raise LocalLauncherFailure("broker_preflight_identity_invalid")
    try:
        return OneShotPreflightResultV1(
            dispatch_ticket=_mapping_text_v1(result, "dispatch_ticket"),
            task_code=_mapping_text_v1(result, "task_code"),
            dispatch_mode=OneShotDispatchModeV1(_mapping_text_v1(result, "dispatch_mode")),
            authenticated_peer_pid=_mapping_int_v1(result, "authenticated_peer_pid"),
            next_sequence=_mapping_int_v1(result, "next_sequence"),
            producer_artifact_digest=_mapping_text_v1(result, "producer_artifact_digest"),
            producer_profile_digest=_mapping_text_v1(result, "producer_profile_digest"),
            task_result_profile_id=_mapping_text_v1(result, "task_result_profile_id"),
            candidate_lock_digest=_mapping_text_v1(result, "candidate_lock_digest"),
            version_manifest_digest=_mapping_text_v1(result, "version_manifest_digest"),
            profile_runtime_seconds=_mapping_int_v1(result, "profile_runtime_seconds"),
            host_boot_id=_mapping_optional_text_v1(result, "host_boot_id"),
            preclaim_boottime_ns=_mapping_optional_uint64_v1(result, "preclaim_boottime_ns"),
            profile_deadline_boottime_ns=_mapping_optional_uint64_v1(
                result,
                "profile_deadline_boottime_ns",
            ),
        )
    except (LocalLauncherContractError, ValueError, TypeError):
        raise LocalLauncherFailure("broker_preflight_identity_invalid") from None


def _parse_observation_result_v1(
    result: Mapping[str, object],
) -> tuple[OneShotRuntimeObservationV1, str]:
    """解析 broker 非业务观察及其恢复出的旧 launcher 身份。"""

    if set(result) != {"observation", "recovered_launcher_invocation_ref"}:
        raise LocalLauncherFailure("broker_observation_identity_invalid")
    raw_observation = result.get("observation")
    if not isinstance(raw_observation, Mapping):
        raise LocalLauncherFailure("broker_observation_identity_invalid")
    fields = set(OneShotRuntimeObservationV1.__dataclass_fields__)
    if set(raw_observation) != fields:
        raise LocalLauncherFailure("broker_observation_identity_invalid")
    try:
        observation = OneShotRuntimeObservationV1(
            dispatch_ref=_mapping_text_v1(raw_observation, "dispatch_ref"),
            task_code=_mapping_text_v1(raw_observation, "task_code"),
            outbox_ref=_mapping_text_v1(raw_observation, "outbox_ref"),
            attempt_count=_mapping_int_v1(raw_observation, "attempt_count"),
            container_id=_mapping_optional_text_v1(raw_observation, "container_id"),
            producer_artifact_digest=_mapping_text_v1(raw_observation, "producer_artifact_digest"),
            producer_profile_digest=_mapping_text_v1(raw_observation, "producer_profile_digest"),
            candidate_lock_digest=_mapping_text_v1(raw_observation, "candidate_lock_digest"),
            version_manifest_digest=_mapping_text_v1(raw_observation, "version_manifest_digest"),
            input_digest=_mapping_text_v1(raw_observation, "input_digest"),
            container_lifecycle_state=OneShotContainerLifecycleV1(
                _mapping_text_v1(raw_observation, "container_lifecycle_state")
            ),
            database_claimed_at=_parse_rpc_utc_v1(_mapping_text_v1(raw_observation, "database_claimed_at")),
            host_boot_id=_mapping_text_v1(raw_observation, "host_boot_id"),
            preclaim_boottime_ns=_mapping_uint64_v1(raw_observation, "preclaim_boottime_ns"),
            started_boottime_ns=_mapping_optional_uint64_v1(raw_observation, "started_boottime_ns"),
            profile_deadline_boottime_ns=_mapping_uint64_v1(
                raw_observation,
                "profile_deadline_boottime_ns",
            ),
            deadline_state=OneShotDeadlineStateV1(_mapping_text_v1(raw_observation, "deadline_state")),
            started_at=_mapping_optional_utc_v1(raw_observation, "started_at"),
            completed_at=_mapping_optional_utc_v1(raw_observation, "completed_at"),
            exit_code=_mapping_optional_int_v1(raw_observation, "exit_code"),
            producer_result_state=OneShotProducerResultStateV1(
                _mapping_text_v1(raw_observation, "producer_result_state")
            ),
            observed_at=_parse_rpc_utc_v1(_mapping_text_v1(raw_observation, "observed_at")),
        )
        recovered = _mapping_text_v1(result, "recovered_launcher_invocation_ref")
        recovered_uuid = UUID(recovered)
        if recovered_uuid.version != 7 or str(recovered_uuid) != recovered:
            raise ValueError("recovered launcher invocation ref invalid")
    except (LocalLauncherContractError, ValueError, TypeError):
        raise LocalLauncherFailure("broker_observation_identity_invalid") from None
    return observation, recovered


def _build_task_input_v1(
    task: OutboxTaskV1,
    *,
    preflight: OneShotTaskPreflightV1,
    baseline: KnowledgeContractBaselineV1,
) -> OneShotTaskInputV1:
    """从已领取行及 ticket 的 host_boot_id、preclaim_boottime_ns、
    profile_deadline_boottime_ns 提取 verifier 共享的唯一输入字段集。
    """

    if (
        task.database_claimed_at is None
        or preflight.host_boot_id is None
        or preflight.preclaim_boottime_ns is None
        or preflight.profile_deadline_boottime_ns is None
        or task.task_type is not preflight.task_type
    ):
        raise LocalLauncherFailure("broker_task_input_identity_mismatch")
    try:
        payload = task.payload_object()
        task_payload = {key: value for key, value in payload.items() if key != "reconciliation"}
        return OneShotTaskInputV1(
            outbox_ref=task.outbox_ref,
            operation_ref=task.operation_ref,
            attempt_count=task.attempt_count,
            task_code=task.task_type.value,
            candidate_lock_digest=baseline.candidate_lock_digest,
            version_manifest_digest=baseline.version_manifest_digest,
            database_claimed_at=task.database_claimed_at,
            host_boot_id=preflight.host_boot_id,
            preclaim_boottime_ns=preflight.preclaim_boottime_ns,
            profile_deadline_boottime_ns=preflight.profile_deadline_boottime_ns,
            task_input=task_payload,
        )
    except (AttributeError, LocalLauncherContractError, ValueError, TypeError):
        raise LocalLauncherFailure("broker_task_input_identity_mismatch") from None


def _stage_task_input_descriptor_v1(
    task_input: OneShotTaskInputV1 | TaskDiagnosticRequestV1 | DeletionClaimInspectionV1,
    *,
    input_root: Path,
) -> tuple[int, Path, Path]:
    """在私有 tmpfs 根 create-new 写入、fsync、关闭并只读重开输入文件。"""

    _require_task_input_root_v1(input_root)
    directory = input_root / task_input.outbox_ref
    path = directory / "input.json"
    writer: int | None = None
    try:
        os.mkdir(directory, 0o700)
        writer = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
        payload = task_input.canonical_bytes
        offset = 0
        while offset < len(payload):
            written = os.write(writer, payload[offset:])
            if written <= 0:
                raise OSError("task input short write")
            offset += written
        os.fchmod(writer, 0o400)
        os.fsync(writer)
        os.close(writer)
        writer = None
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        opened = os.fstat(descriptor)
        named = os.lstat(path)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_nlink != 1
            or opened.st_uid != os.getuid()
            or opened.st_gid != os.getgid()
            or stat.S_IMODE(opened.st_mode) != 0o400
            or not os.path.samestat(opened, named)
        ):
            os.close(descriptor)
            raise OSError("task input identity")
        return descriptor, path, directory
    except OSError:
        if writer is not None:
            os.close(writer)
        _cleanup_task_input_descriptor_v1(path, directory)
        raise LocalLauncherFailure("broker_task_input_unavailable") from None


def _require_task_input_root_v1(input_root: Path) -> None:
    """领取前和实际写入前核对同一私有暂存根，缺件不产生新的已领取任务。

    参数:
        input_root（Path）表示宿主已挂载、由当前服务身份独占的容器暂存根。
    """
    if os.name != "posix":
        raise LocalLauncherFailure("broker_task_input_unavailable")
    try:
        root_stat = os.lstat(input_root)
    except OSError:
        raise LocalLauncherFailure("broker_task_input_unavailable") from None
    if (
        not stat.S_ISDIR(root_stat.st_mode)
        or root_stat.st_uid != os.getuid()
        or root_stat.st_gid != os.getgid()
        or stat.S_IMODE(root_stat.st_mode) != 0o700
    ):
        raise LocalLauncherFailure("broker_task_input_unavailable")


def _cleanup_task_input_descriptor_v1(path: Path, directory: Path) -> None:
    """只删除本次 outbox 的输入文件与精确空目录。"""

    try:
        path.unlink(missing_ok=True)
        directory.rmdir()
    except OSError:
        raise LocalLauncherFailure("broker_task_input_cleanup_failed") from None


def validate_one_shot_launch_result_v1(result: Mapping[str, object]) -> None:
    """核对 launch 只返回动态实例摘要和完整容器 ID。"""

    if set(result) != {"dispatch_ref", "container_id"}:
        raise LocalLauncherFailure("broker_launch_response_invalid")
    dispatch_ref = result.get("dispatch_ref")
    container_id = result.get("container_id")
    if (
        not isinstance(dispatch_ref, str)
        or re.fullmatch(r"sha256:[0-9a-f]{64}", dispatch_ref) is None
        or not isinstance(container_id, str)
        or re.fullmatch(r"[0-9a-f]{64}", container_id) is None
    ):
        raise LocalLauncherFailure("broker_launch_response_invalid")


def _mapping_text_v1(value: Mapping[str, object], field_name: str) -> str:
    """读取非空文本字段。"""

    item = value.get(field_name)
    if not isinstance(item, str) or not item:
        raise ValueError(field_name)
    return item


def _mapping_optional_text_v1(value: Mapping[str, object], field_name: str) -> str | None:
    """读取 null 或非空文本字段。"""

    item = value.get(field_name)
    if item is None:
        return None
    return _mapping_text_v1(value, field_name)


def _mapping_int_v1(value: Mapping[str, object], field_name: str) -> int:
    """读取严格整数并拒绝 bool。"""

    item = value.get(field_name)
    if type(item) is not int:
        raise ValueError(field_name)
    return item


def _mapping_optional_int_v1(value: Mapping[str, object], field_name: str) -> int | None:
    """读取 null 或严格整数。"""

    return None if value.get(field_name) is None else _mapping_int_v1(value, field_name)


def _mapping_uint64_v1(value: Mapping[str, object], field_name: str) -> int:
    """读取无前导零 uint64 十进制文本。"""

    text = _mapping_text_v1(value, field_name)
    if re.fullmatch(r"0|[1-9][0-9]{0,19}", text) is None:
        raise ValueError(field_name)
    parsed = int(text)
    if parsed > 18_446_744_073_709_551_615:
        raise ValueError(field_name)
    return parsed


def _mapping_optional_uint64_v1(value: Mapping[str, object], field_name: str) -> int | None:
    """读取 null 或规范 uint64 文本。"""

    return None if value.get(field_name) is None else _mapping_uint64_v1(value, field_name)


def _parse_rpc_utc_v1(value: str) -> datetime:
    """解析 RPC 固定六位微秒 UTC 文本。"""

    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)


def _mapping_optional_utc_v1(value: Mapping[str, object], field_name: str) -> datetime | None:
    """读取 null 或 RPC UTC 时间。"""

    item = _mapping_optional_text_v1(value, field_name)
    return None if item is None else _parse_rpc_utc_v1(item)


__all__ = ["PosixOneShotTaskRuntimeV1"]
