"""按已登记任务类型执行待办、独立对账及终态清理。"""

from __future__ import annotations

import time
from collections.abc import Callable
from hashlib import sha256

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_MAINTENANCE_UID_V1
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from agent_contracts.observability.failure_location import write_failure_location_v1
from agent_contracts.observability.phases import observe_runtime_phase_v1
from knowledge_base.domain.governance.cas_reclaim import CasReclaimTerminalInspectionV1
from knowledge_base.domain.governance.control import (
    InternalControlCommandV1,
    InternalControlTaskResultV1,
    InternalDueTaskSetV1,
    InternalScheduledInvocationV1,
    require_caller_uid_v1,
)
from knowledge_base.domain.governance.deletion import BuildRetirementObservationV1, LocalDeletionBindingV1
from knowledge_base.domain.governance.deletion_claim import DELETION_CLAIM_TASK_TYPES_V1
from knowledge_base.domain.governance.outbox import (
    DueScanTypeV1,
    OutboxClaimActionV1,
    OutboxTaskCompletionV1,
    OutboxTaskStateV1,
    OutboxTaskTypeV1,
    OutboxTaskV1,
    QdrantControlActionV1,
    task_profile_runtime_seconds_v1,
)
from knowledge_base.ports.outbox import (
    OneShotTaskPreflightV1,
    OneShotTaskRuntimePort,
    OutboxTaskRepositoryPort,
    TaskDiagnosticPreflightV1,
)


class InternalControlSchedulerError(RuntimeError):
    """固定内部路由无法在冻结任务边界内安全完成。"""


class InternalControlScheduler:
    """读取数据库已提交任务，分开普通执行与原任务身份对账。"""

    def __init__(
        self,
        repository: OutboxTaskRepositoryPort,
        runtime: OneShotTaskRuntimePort,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """绑定任务仓储、一次性执行运行时和本轮共享的单调时钟。

        参数:
            repository（OutboxTaskRepositoryPort）表示检查、领取并完成数据库待办的端口。
            runtime（OneShotTaskRuntimePort）表示预检、执行及对账已登记一次性任务的端口。
            monotonic（Callable[[], float]）表示计算固定调度总期限的单调时钟。
        """

        self._repository = repository
        self._runtime = runtime
        self._monotonic = monotonic

    async def run_fixed_due_command(
        self,
        invocation: InternalScheduledInvocationV1,
        *,
        caller_uid: int,
    ) -> InternalControlTaskResultV1:
        """执行数据库已定义范围，不接受 task type、路径或 payload 透传。

        参数:
            invocation（InternalScheduledInvocationV1）表示固定命令与适用任务集合；各路由内建未知结果对账。
            caller_uid（int）表示本任务固定维护账户或受信 root 的已认证 UID。

        返回:
            InternalControlTaskResultV1: 本轮处理数量与安全身份摘要组成的维护结果。
        """

        if not isinstance(invocation, InternalScheduledInvocationV1):
            raise InternalControlSchedulerError("internal_command_not_schedulable")
        command, task_set = invocation.command, invocation.task_set
        trusted_uid = require_caller_uid_v1(caller_uid)
        if command is InternalControlCommandV1.ACCESS_CHANGE_PUBLISH_DUE:
            if trusted_uid != 0:
                raise InternalControlSchedulerError("internal_command_not_schedulable")
            return await self._run_access_change_due_v1(command)
        if not isinstance(task_set, InternalDueTaskSetV1) or trusted_uid != (
            KNOWLEDGE_MAINTENANCE_UID_V1 if task_set is InternalDueTaskSetV1.QDRANT_CONTROL else 0
        ):
            raise InternalControlSchedulerError("internal_command_not_schedulable")
        task_type = task_set.task_type
        maximum_runtime = task_profile_runtime_seconds_v1(task_type)
        deadline = self._monotonic() + maximum_runtime
        records: list[dict[str, object]] = []
        related: set[str] = set()
        if not await self._prepare_normal_drain_v1(task_type, records=records, deadline=deadline, related=related):
            return _task_result(command, task_set, records, related)
        await self._drain_normal(task_type, records=records, deadline=deadline, related=related)
        if task_type is OutboxTaskTypeV1.DELETION:
            await self._recover_cas_lifecycle_v1(deadline=deadline)
        return _task_result(command, task_set, records, related)

    async def _prepare_normal_drain_v1(
        self,
        task_type: OutboxTaskTypeV1,
        *,
        records: list[dict[str, object]],
        deadline: float,
        related: set[str],
    ) -> bool:
        """恢复残留并对账；未解决残留或已持久化未知结果统一阻断本轮普通派发。"""
        residual_pending = await self._recover_terminal_cleanup_v1(task_type, records=records, related=related)
        if task_type is OutboxTaskTypeV1.DELETION:
            await self._recover_cas_lifecycle_v1(deadline=deadline)
        before_reconcile = len(records)
        await self._drain_reconcile(task_type, records=records, deadline=deadline, related=related)
        if records and records[-1]["state"] == OutboxTaskStateV1.RESULT_UNKNOWN.value:
            return False
        return not residual_pending or len(records) > before_reconcile

    async def _recover_cas_lifecycle_v1(self, *, deadline: float) -> None:
        """复用删除调度恢复终态槽，并对已放弃的发布组准备回收。"""
        after_ref: str | None = None
        while self._monotonic() < deadline:
            tasks = await self._repository.read_terminal_cas_deletions(after_ref=after_ref)
            for task in tasks:
                if self._monotonic() >= deadline:
                    return
                inspection = CasReclaimTerminalInspectionV1.from_task(task)
                if await self._runtime.verify_completed_cas_reclaim_absent(inspection):
                    await self._repository.close_cas_deletion(inspection)
            if len(tasks) < 100:
                break
            after_ref = tasks[-1].outbox_ref
        after_ref = None
        while self._monotonic() < deadline:
            producers = await self._repository.read_abandoned_cas_publications(after_ref=after_ref)
            for producer in producers:
                if self._monotonic() >= deadline:
                    return
                proof = await self._runtime.require_cas_producer_absent(producer)
                if proof is not None:
                    await self._repository.prepare_cas_reclaim(producer, absence_digest=proof)
            if len(producers) < 100:
                break
            after_ref = producers[-1].publication_ref

    async def _recover_terminal_cleanup_v1(
        self, task_type: OutboxTaskTypeV1, *, records: list[dict[str, object]], related: set[str],
    ) -> bool:
        """只读原尝试的数据库终态，再恢复清理；不重领已采用任务或给宿主数据库凭据。"""
        preflight = await self._runtime.require_profile(task_type, reconcile_only=True)
        _require_preflight_identity(preflight, task_type=task_type,
                                    reconcile_only=True, anchors_bound=False)
        terminal: OutboxTaskV1 | None = None
        try:
            original = await self._runtime.inspect_task_residual(preflight=preflight)
            if original is not None:
                related.add(original.operation_ref)
                terminal = await self._repository.read_terminal(original)
        except BaseException:
            await self._runtime.finalize_preflight(preflight, task=None, result_persisted=False, result_adopted=False)
            raise
        # 发送或响应失败后，原 owner 或已采用清理记录仍绑定下次精确读取。
        await self._runtime.finalize_preflight(
            preflight, task=terminal, result_persisted=terminal is not None, result_adopted=terminal is not None,
        )
        if terminal is not None:
            records.append({"outbox_ref": terminal.outbox_ref, "state": terminal.state.value,
                            "task_type": terminal.task_type.value})
        return original is not None and terminal is None

    async def _run_access_change_due_v1(self, command: InternalControlCommandV1) -> InternalControlTaskResultV1:
        """先读取备份状态；已启用环境核对发布运行时，新环境只执行本地到期事务。"""

        deadline = self._monotonic() + task_profile_runtime_seconds_v1(OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH)
        records: list[dict[str, object]] = []
        related: set[str] = set()
        if not await self._repository.requires_access_change_publication():
            # 每轮有界处理，到期后查询与恢复仍按数据库期限禁读，不等维护轮次。
            # 首次备份若并发生效，扫描事务会自行创建发布任务，由下一轮按新状态处理。
            for _ in range(100):
                if self._monotonic() >= deadline:
                    break
                expired = await self._repository.scan_due(DueScanTypeV1.SOURCE_RIGHTS_EXPIRY, caller_uid=0)
                if expired is None:
                    break
                related.add(expired.operation_ref)
            deletion = await self._repository.scan_due(DueScanTypeV1.DELETION, caller_uid=0)
            if deletion is not None:
                related.add(deletion.operation_ref)
            return _task_result(command, None, records, related)
        task_type = OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH
        if not await self._prepare_normal_drain_v1(task_type, records=records, deadline=deadline, related=related):
            return _task_result(command, None, records, related)
        while self._monotonic() < deadline:
            expired = await self._repository.scan_due(DueScanTypeV1.SOURCE_RIGHTS_EXPIRY, caller_uid=0)
            deletion = await self._repository.scan_due(DueScanTypeV1.DELETION, caller_uid=0)
            related.update(item.operation_ref for item in (expired, deletion) if item is not None)
            previous_count = len(records)
            await self._drain_normal(task_type, records=records, deadline=deadline, related=related)
            if (
                expired is None
                or len(records) == previous_count
                or records[-1]["state"] == OutboxTaskStateV1.RESULT_UNKNOWN.value
            ):
                break
        return _task_result(command, None, records, related)

    async def _drain_reconcile(
        self,
        task_type: OutboxTaskTypeV1,
        *,
        records: list[dict[str, object]],
        deadline: float,
        related: set[str],
    ) -> None:
        """先锁定实际候选，再准备只读对账票据；恢复原锚点后领取，独立诊断在提交后执行。"""

        while self._monotonic() < deadline:
            preflight: OneShotTaskPreflightV1 | TaskDiagnosticPreflightV1 | None = None
            try:
                async with self._repository.reconcile_transaction(task_type) as transaction:
                    candidate = await transaction.inspect_due()
                    if candidate is None:
                        return
                    _require_reconcile_candidate(candidate, task_type=task_type)
                    related.add(candidate.operation_ref)
                    original_preflight = await self._runtime.require_profile(task_type, reconcile_only=True)
                    preflight = original_preflight
                    _require_preflight_identity(
                        preflight, task_type=task_type, reconcile_only=True, anchors_bound=False,
                    )
                    if self._monotonic() >= deadline:
                        task = None
                    else:
                        bound_preflight = await self._runtime.bind_reconcile_candidate(
                            candidate,
                            preflight=original_preflight,
                        )
                        if bound_preflight is None:
                            task = None
                        else:
                            _require_bound_reconcile_preflight(
                                original=original_preflight,
                                bound=bound_preflight,
                                task_type=task_type,
                            )
                            preflight = bound_preflight
                            task = _require_claimed_reconcile_identity(
                                candidate,
                                await transaction.claim_inspected(candidate),
                            )
            except BaseException:
                if preflight is not None:
                    await self._runtime.finalize_preflight(
                        preflight, task=None, result_persisted=False, result_adopted=False,
                    )
                raise
            if task is None:
                await self._runtime.finalize_preflight(
                    preflight,
                    task=None,
                    result_persisted=False,
                    result_adopted=False,
                )
                return
            try:
                try:
                    with observe_runtime_phase_v1(
                        "reconcile", operation_ref=task.operation_ref, task_ref=task.outbox_ref,
                    ):
                        completion = await self._runtime.reconcile(task, preflight=preflight)
                except Exception as error:
                    # 只读观察失败不能证明副作用不存在；立即归还未知态，避免把同一行
                    # 持续 claim→result_unknown 到运行期限。
                    write_failure_location_v1(error)
                    completion = OutboxTaskCompletionV1.still_unknown()
                await self._complete_and_record(task, completion, records=records)
            except BaseException:
                await self._runtime.finalize_preflight(
                    preflight,
                    task=task,
                    result_persisted=False,
                    result_adopted=False,
                )
                raise
            await self._runtime.finalize_preflight(
                preflight,
                task=task,
                result_persisted=True,
                result_adopted=completion.terminal_state in {OutboxTaskStateV1.SUCCEEDED, OutboxTaskStateV1.FAILED},
            )
            if completion.terminal_state is OutboxTaskStateV1.RESULT_UNKNOWN:
                return

    async def _drain_normal(
        self,
        task_type: OutboxTaskTypeV1,
        *,
        records: list[dict[str, object]],
        deadline: float,
        related: set[str],
    ) -> None:
        """按任务类型领取并执行待办；支持候选检查的类型在同一事务内先查候选再准备资源。"""

        while self._monotonic() < deadline:
            preflight = None
            try:
                if task_type in DELETION_CLAIM_TASK_TYPES_V1:
                    async with self._repository.normal_claim_transaction(task_type) as transaction:
                        candidate = await transaction.inspect_due()
                        if candidate is None:
                            return
                        with observe_runtime_phase_v1(
                            "resource_preparation",
                            operation_ref=candidate.operation_ref, task_ref=candidate.outbox_ref,
                        ):
                            preflight = await self._normal_preflight_v1(task_type)
                        if self._monotonic() >= deadline:
                            task = None
                        else:
                            with observe_runtime_phase_v1(
                                "binding_verification",
                                operation_ref=candidate.operation_ref, task_ref=candidate.outbox_ref,
                            ):
                                await self._runtime.verify_deletion_claim(candidate, preflight=preflight)
                            if self._monotonic() >= deadline:
                                raise InternalControlSchedulerError("deletion_claim_deadline_exhausted")
                            task = await transaction.claim_inspected(candidate)
                else:
                    preflight = await self._normal_preflight_v1(task_type)
                    task = (
                        await self._repository.claim_next(task_type, action=OutboxClaimActionV1.CLAIM_NEXT)
                        if self._monotonic() < deadline else None
                    )
            except BaseException:
                if preflight is not None:
                    await self._runtime.finalize_preflight(
                        preflight, task=None, result_persisted=False, result_adopted=False,
                    )
                raise
            if task is None:
                await self._runtime.finalize_preflight(
                    preflight,
                    task=None,
                    result_persisted=False,
                    result_adopted=False,
                )
                return
            try:
                task = _require_normal_claim_identity(task, task_type=task_type)
                related.add(task.operation_ref)
            except InternalControlSchedulerError:
                await self._runtime.finalize_preflight(
                    preflight,
                    task=None,
                    result_persisted=False,
                    result_adopted=False,
                )
                raise
            try:
                try:
                    phase = (
                        "cleanup" if task_type is OutboxTaskTypeV1.DELETION else
                        "revoke" if task_type is OutboxTaskTypeV1.QDRANT_CONTROL
                        and task.payload_object().get("action_code")
                        == QdrantControlActionV1.WRITER_CREDENTIAL_REVOKE.value
                        else "dispatch"
                    )
                    with observe_runtime_phase_v1(phase, operation_ref=task.operation_ref, task_ref=task.outbox_ref):
                        completion = await self._runtime.execute(task, preflight=preflight)
                except Exception as error:
                    # 领取后任何未分类异常都可能发生在副作用提交之后；只能持久化未知，
                    # 不能把异常当作“未执行”并允许盲重放。
                    write_failure_location_v1(error)
                    completion = OutboxTaskCompletionV1.still_unknown()
                await self._complete_and_record(task, completion, records=records)
            except BaseException:
                await self._runtime.finalize_preflight(
                    preflight,
                    task=task,
                    result_persisted=False,
                    result_adopted=False,
                )
                raise
            retired = await self._runtime.finalize_preflight(
                preflight, task=task, result_persisted=True,
                result_adopted=completion.terminal_state in {OutboxTaskStateV1.SUCCEEDED, OutboxTaskStateV1.FAILED},
            )
            if (retired is not None and completion.terminal_state is OutboxTaskStateV1.SUCCEEDED
                    and completion.verified_result_object().get("writer_credential_negative_probe_verified") is True
                    and completion.external_result_digest is not None):
                await self._complete_retired_targets(task, retired, completion.external_result_digest, records)
            if completion.terminal_state is OutboxTaskStateV1.RESULT_UNKNOWN:
                return

    async def _complete_retired_targets(
        self, revoke: OutboxTaskV1, retired: BuildRetirementObservationV1, revoke_digest: bytes,
        records: list[dict[str, object]],
    ) -> None:
        """只采用原撤权已观察到的两处缺席。其他任务及曾被领取的删除继续由原服务处置。"""
        for _ in range(2):
            async with self._repository.normal_claim_transaction(OutboxTaskTypeV1.DELETION) as transaction:
                candidate = await transaction.inspect_due()
                if (candidate is None or candidate.state is not OutboxTaskStateV1.PENDING or candidate.attempt_count
                        or candidate.operation_ref != retired.operation_ref or candidate.space_ref != revoke.space_ref):
                    return
                payload = candidate.payload_object()
                context = payload.get("server_claim_context")
                if (not isinstance(context, dict) or context.get("trigger_object_kind") != "build_attempt"
                        or context.get("trigger_object_ref") != retired.attempt_ref
                        or payload.get("attempt_ref") != retired.attempt_ref
                        or payload.get("target_kind") not in {"writer_credential", "build_workspace"}
                        or payload.get("terminal_reason_code") != "successful_index_finalization"):
                    return
                claimed = await transaction.claim_inspected(candidate)
                binding = LocalDeletionBindingV1.from_claimed_payload(claimed.payload_object())
                result = retired.result_for(binding, revoke_digest)
                # 此摘要能用两条持久待办重算，明确记载由宿主直接观察，无需虚构删除容器回执。
                record = {"method": "adopted_build_retirement", "revoke_ref": revoke.outbox_ref,
                          "outbox_ref": claimed.outbox_ref, "result": result}
                completed = await transaction.complete_inspected(claimed, OutboxTaskCompletionV1(
                    terminal_state=OutboxTaskStateV1.SUCCEEDED,
                    external_result_digest=sha256(canonical_json_bytes_v1(record)).digest(), verified_result=result,
                ))
                records.append({"outbox_ref": completed.outbox_ref, "state": completed.state.value,
                                "task_type": completed.task_type.value})

    async def _normal_preflight_v1(self, task_type: OutboxTaskTypeV1) -> OneShotTaskPreflightV1:
        """普通领取共用同一票据身份检查；只读候选存在不代表已取得执行许可。"""
        preflight = await self._runtime.require_profile(task_type, reconcile_only=False)
        _require_preflight_identity(
            preflight, task_type=task_type, reconcile_only=False, anchors_bound=True,
        )
        return preflight

    async def _complete_and_record(
        self,
        task: OutboxTaskV1,
        completion: OutboxTaskCompletionV1,
        *,
        records: list[dict[str, object]],
    ) -> None:
        """提交完成函数并只保留安全任务身份摘要。"""

        completed = await self._repository.complete(task, completion)
        record: dict[str, object] = {
            "outbox_ref": completed.outbox_ref,
            "state": completed.state.value,
            "task_type": completed.task_type.value,
        }
        if completion.worker_failure is not None:
            record["worker_failure"] = {
                "operation_ref": task.operation_ref,
                **completion.worker_failure.to_json_object(),
            }
        records.append(record)


def _require_preflight_identity(
    preflight: object,
    *,
    task_type: OutboxTaskTypeV1,
    reconcile_only: bool,
    anchors_bound: bool,
) -> OneShotTaskPreflightV1:
    """在数据库动作前拒绝 broker 类型、模式、host_boot_id、preclaim_boottime_ns
    或 profile_deadline_boottime_ns 与登记值不一致的结果。
    """

    if (
        not isinstance(preflight, OneShotTaskPreflightV1)
        or preflight.task_type is not task_type
        or preflight.reconcile_only is not reconcile_only
        or preflight.runtime_anchors_bound is not anchors_bound
    ):
        raise InternalControlSchedulerError("task_preflight_identity_mismatch")
    return preflight


def _require_reconcile_candidate(
    candidate: object,
    *,
    task_type: OutboxTaskTypeV1,
) -> OutboxTaskV1:
    """检查动作只允许返回带原始 claimed_at 的 running/未知候选。"""

    if (
        not isinstance(candidate, OutboxTaskV1)
        or candidate.task_type is not task_type
        or candidate.database_claimed_at is None
        or candidate.state not in {OutboxTaskStateV1.RUNNING, OutboxTaskStateV1.RESULT_UNKNOWN}
    ):
        raise InternalControlSchedulerError("reconcile_inspection_identity_invalid")
    return candidate


def _require_bound_reconcile_preflight(
    *,
    original: OneShotTaskPreflightV1,
    bound: object,
    task_type: OutboxTaskTypeV1,
) -> OneShotTaskPreflightV1 | TaskDiagnosticPreflightV1:
    """旧实例只补原三锚点；已登记任务确证原 producer 缺失时使用同票据的固定诊断绑定。

    两种分支都不得替换父票据和运行时 profile，诊断分支不伪造原运行锚点。
    """

    if isinstance(bound, TaskDiagnosticPreflightV1):
        if bound.preflight is not original or task_type is not bound.request.task_type:
            raise InternalControlSchedulerError("reconcile_preflight_ticket_mismatch")
        return bound
    checked = _require_preflight_identity(
        bound,
        task_type=task_type,
        reconcile_only=True,
        anchors_bound=True,
    )
    if checked.sequence != original.sequence or checked.profile_runtime_seconds != original.profile_runtime_seconds:
        raise InternalControlSchedulerError("reconcile_preflight_ticket_mismatch")
    return checked


def _require_claimed_reconcile_identity(
    candidate: OutboxTaskV1,
    claimed: object,
) -> OutboxTaskV1:
    """确保 reconcile_next 保留被锁行的身份、尝试次数和原始 payload.reconciliation.claimed_at。"""

    if (
        not isinstance(claimed, OutboxTaskV1)
        or claimed.outbox_ref != candidate.outbox_ref
        or claimed.operation_ref != candidate.operation_ref
        or claimed.task_type is not candidate.task_type
        or claimed.attempt_count != candidate.attempt_count
        or claimed.database_claimed_at != candidate.database_claimed_at
        or claimed.state is not OutboxTaskStateV1.RUNNING
        or not claimed.reconcile_only
    ):
        raise InternalControlSchedulerError("reconcile_claim_identity_mismatch")
    return claimed


def _require_normal_claim_identity(
    task: object,
    *,
    task_type: OutboxTaskTypeV1,
) -> OutboxTaskV1:
    """普通领取必须返回同类型、带数据库 claimed_at 且尚未标记只读对账的运行任务。"""

    if (
        not isinstance(task, OutboxTaskV1)
        or task.task_type is not task_type
        or task.state is not OutboxTaskStateV1.RUNNING
        or task.database_claimed_at is None
        or task.reconcile_only
    ):
        raise InternalControlSchedulerError("normal_claim_identity_mismatch")
    return task


def _task_result(
    command: InternalControlCommandV1,
    task_set: InternalDueTaskSetV1 | None,
    records: list[dict[str, object]],
    related: set[str],
) -> InternalControlTaskResultV1:
    """对稳定安全摘要求哈希，不包含 payload、路径或外部原始任务结果。"""

    digest = sha256(
        canonical_json_bytes_v1(
            {
                "command": command.value,
                "outbox_results": records,
                "schema_version": 1,
                "task_set": None if task_set is None else task_set.value,
            }
        )
    ).digest()
    return InternalControlTaskResultV1(
        command=command,
        processed_count=len(records),
        result_digest=digest,
        related_operation_refs=tuple(sorted(related)),
        worker_failures=tuple({
            "outbox_ref": record["outbox_ref"], "task_type": record["task_type"], **failure,
        } for record in records if isinstance(failure := record.get("worker_failure"), dict)),
    )


__all__ = [
    "InternalControlSchedulerError",
    "InternalControlScheduler",
]
