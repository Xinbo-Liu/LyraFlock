"""按数据库业务身份启动一个知识版本的向量索引构建。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from typing import Final, Protocol

from agent_contracts.knowledge.primitives import KnowledgeContractError, new_uuidv7_v1, require_uuidv7_v1
from knowledge_base.application.build.vector_index_attempt import (
    BuildAttemptRunRequestV1,
    VectorIndexBuildAttemptFailed,
    VectorIndexBuildAttemptRevokeRequestedV1,
    VectorIndexBuildAttemptStateUnknown,
    VectorIndexBuildRevokeRequestFailed,
)
from knowledge_base.domain.build.build_broker import (
    ImportBuildOperationKindV1,
    ImportBuildWorkerInputV1,
    KnowledgeBuildIdentityContextBindingV1,
)
from knowledge_base.domain.build.build_reuse import BuildReuseBaseV1
from knowledge_base.domain.build.vector_build import AbsoluteBuildDeadlineV1
from knowledge_base.domain.execution.local_launcher import LocalLauncherFailure
from knowledge_base.domain.foundation.canonical import is_sha256_v1
from knowledge_base.domain.governance.control import (
    KnowledgeVersionBuildProcessingRequestV1,
    OperationCommandTypeV1,
    OperationStateV1,
    OperationStatusV1,
    require_caller_uid_v1,
)
from knowledge_base.domain.governance.outbox import QDRANT_BUILD_SETUP_ACTION_CODES_V1, OutboxTaskTypeV1
from knowledge_base.ports.build_broker import ImportBuildDispatchPort
from knowledge_base.ports.build_finalization import (
    BuildFinalizationDeferred,
    BuildWakeAcknowledgerPort,
    KnowledgeBuildFinalizerPort,
)
from knowledge_base.ports.control import ImportBuildOperationStatusReaderPort

__all__ = [
    "KnowledgeVersionBuildProcessingError",
    "KnowledgeVersionBuildProcessingServiceV1",
    "KnowledgeVersionBuildRunnerProviderPort",
    "KnowledgeVersionBuildWorkerServiceV1",
]

_SIGNED_INT64_MAX: Final[int] = (1 << 63) - 1
# 仅衔接已启动的外部工作。超过本次短交接窗口时把控制地址交回原耐久接续。
_HANDOFF_SECONDS: Final[float] = 2.0
_HANDOFF_CHECK_SECONDS: Final[float] = 0.25


class KnowledgeVersionBuildProcessingError(RuntimeError):
    """一次类型化知识版本构建无法安全开始或确认。"""

    def __init__(self, failure_code: str) -> None:
        """只保留稳定机器码，不传播数据库、路径或上游异常文本。

        参数:
            failure_code（str）表示可安全返回给控制入口的固定失败分类。
        """

        super().__init__(failure_code)
        self.failure_code = failure_code


class _VectorIndexBuildAttemptRunnerPort(Protocol):
    """向上层暴露一次构建尝试所需的单一运行方法。"""

    async def run(
        self,
        request: BuildAttemptRunRequestV1,
    ) -> VectorIndexBuildAttemptRevokeRequestedV1:
        """运行一个已经由数据库创建的构建尝试。"""

        ...


class KnowledgeVersionBuildRunnerProviderPort(Protocol):
    """按数据库解析身份创建并关闭一次性构建运行时。"""

    def open_runner(
        self,
        *,
        authority_binding: KnowledgeBuildIdentityContextBindingV1,
        worker_start_ref: str,
    ) -> AbstractAsyncContextManager[_VectorIndexBuildAttemptRunnerPort]:
        """按已密封构建权限和工作器引用提供运行器，不接受路径或自由端点。

        参数:
            authority_binding（KnowledgeBuildIdentityContextBindingV1）表示控制端从数据库状态解析并随
                broker 任务密封的构建权限与资源绑定。
            worker_start_ref（str）表示本次工作进程新生成的 UUIDv7 启动标识。

        返回:
            AbstractAsyncContextManager[_VectorIndexBuildAttemptRunnerPort]:
                负责创建并关闭一次性构建运行器的异步上下文。
        """

        ...


class KnowledgeVersionBuildProcessingServiceV1:
    """控制容器解析唯一构建操作，并交给专用宿主 broker 启动。"""

    def __init__(
        self,
        *,
        status_reader: ImportBuildOperationStatusReaderPort,
        dispatcher: ImportBuildDispatchPort,
        finalizer: KnowledgeBuildFinalizerPort | None = None,
        wake_acknowledger: BuildWakeAcknowledgerPort | None = None,
    ) -> None:
        """注入控制角色只读状态与当前 invocation 的具名 broker 客户端。

        参数:
            status_reader（ImportBuildOperationStatusReaderPort）表示重读数据库操作状态和密封身份的端口。
            dispatcher（ImportBuildDispatchPort）表示只接受具名构建绑定的一次性宿主调度端口。
            finalizer（KnowledgeBuildFinalizerPort | None）表示独立回读封存资料和删除结果后决定采用的端口；
                未装配时不能完成构建采用。
        """

        if not callable(getattr(status_reader, "read_operation_status", None)):
            raise TypeError("knowledge_version_build_status_reader_invalid")
        if not callable(getattr(dispatcher, "launch", None)):
            raise TypeError("knowledge_version_build_dispatcher_invalid")
        self._status_reader = status_reader
        self._dispatcher = dispatcher
        self._finalizer = finalizer
        self._wake_acknowledger = wake_acknowledger

    async def run(
        self,
        operation: KnowledgeVersionBuildProcessingRequestV1,
        *,
        caller_uid: int,
    ) -> OperationStatusV1:
        """前置任务已在执行时短暂衔接其真实结果；仍未就绪则释放控制地址。

        参数:
            operation（KnowledgeVersionBuildProcessingRequestV1）表示待处理的知识版本构建操作引用。
            caller_uid（int）表示必须为零的 direct-root 调用者身份。

        返回:
            OperationStatusV1: broker 接受任务后从数据库重新读取并核验的操作状态。
        """

        try:
            return await self._run(operation, caller_uid=caller_uid)
        finally:
            if self._wake_acknowledger is not None:
                self._wake_acknowledger.close()

    async def _run(
        self, operation: KnowledgeVersionBuildProcessingRequestV1, *, caller_uid: int,
    ) -> OperationStatusV1:
        """一次受理状态处理内完成派发或收尾，保持身份探测和终态反馈的连接连续。"""
        if not isinstance(operation, KnowledgeVersionBuildProcessingRequestV1):
            raise KnowledgeContractError("知识版本构建内部操作必须使用固定 DTO")
        if require_caller_uid_v1(caller_uid) != 0:
            raise KnowledgeContractError("process-knowledge-version-build 只允许 direct-root")

        before = await self._read_status(operation.operation_ref)
        handoff_until = time.monotonic() + _HANDOFF_SECONDS
        while (before.operation_ref == operation.operation_ref
               and before.command_type is OperationCommandTypeV1.KNOWLEDGE_VERSION_BUILD
               and _qdrant_setup_in_progress(before, running_only=True)
               and time.monotonic() < handoff_until):
            # 每次读取均已结束事务。只等持有本尝试领取的生产者，未领取及异常状态立即让位。
            await asyncio.sleep(_HANDOFF_CHECK_SECONDS)
            before = await self._read_status(operation.operation_ref)
        if (
            before.operation_ref != operation.operation_ref
            or before.command_type is not OperationCommandTypeV1.KNOWLEDGE_VERSION_BUILD
        ):
            raise KnowledgeVersionBuildProcessingError("knowledge_version_build_operation_mismatch")
        if before.state in {
            OperationStateV1.SUCCEEDED, OperationStateV1.FAILED_RETRYABLE, OperationStateV1.FAILED_TERMINAL,
        }:
            await self._ack_terminal(operation.operation_ref, before.state)
            return before
        if before.state is OperationStateV1.RUNNING:
            attempt = _require_mapping(before.status_detail.to_json_object().get("build_attempt"))
            if attempt.get("state") in {"revoking", "succeeded"}:
                if self._finalizer is None:
                    raise KnowledgeVersionBuildProcessingError("knowledge_version_build_finalizer_unavailable")
                attempt_ref = _require_uuidv7(
                    attempt.get("attempt_ref"), failure_code="knowledge_version_build_identity_incomplete"
                )
                try:
                    while True:
                        try:
                            await self._finalizer.finalize(
                                operation_ref=operation.operation_ref, attempt_ref=attempt_ref,
                            )
                            break
                        except BuildFinalizationDeferred as pending:
                            if (str(pending) not in {
                                "build_finalization_revoke_running", "build_finalization_retirement_pending",
                            } or time.monotonic() >= handoff_until):
                                raise
                            # 撤权生产者正在独立维护地址上执行；清理需要独占宿主时立即让位。
                            await asyncio.sleep(_HANDOFF_CHECK_SECONDS)
                except BuildFinalizationDeferred:
                    await self._defer_wake(operation.operation_ref)
                    return before
                except (OSError, RuntimeError, TypeError, ValueError) as error:
                    raise KnowledgeVersionBuildProcessingError(
                        "knowledge_version_build_finalization_not_ready"
                    ) from error
                after_finalization = await self._read_status(operation.operation_ref)
                if (
                    after_finalization.operation_ref != operation.operation_ref
                    or after_finalization.command_type is not OperationCommandTypeV1.KNOWLEDGE_VERSION_BUILD
                ):
                    raise KnowledgeVersionBuildProcessingError("knowledge_version_build_operation_mismatch")
                if after_finalization.state in {
                    OperationStateV1.SUCCEEDED, OperationStateV1.FAILED_RETRYABLE, OperationStateV1.FAILED_TERMINAL,
                }:
                    await self._ack_terminal(operation.operation_ref, after_finalization.state)
                return after_finalization
        try:
            binding = _resolve_initial_binding(operation, before)
        except KnowledgeVersionBuildProcessingError as error:
            if error.failure_code == "build_qdrant_setup_incomplete" and _qdrant_setup_in_progress(before):
                # 尚未领取或已超出交接窗口，由原完成通知及耐久标记继续。
                return before
            raise
        try:
            await self._dispatcher.launch(binding)
        except LocalLauncherFailure as error:
            raise KnowledgeVersionBuildProcessingError(error.failure_code) from error
        except (OSError, TypeError, ValueError) as error:
            raise KnowledgeVersionBuildProcessingError("knowledge_version_build_broker_unavailable") from error
        after = await self._read_status(operation.operation_ref)
        _require_dispatched_status(after, expected=binding)
        return after

    async def _read_status(self, operation_ref: str) -> OperationStatusV1:
        """读取身份与授权状态，统一映射读取失败并核验结果类型。"""

        try:
            status = await self._status_reader.read_operation_status(operation_ref)
        except Exception as error:
            raise KnowledgeVersionBuildProcessingError("knowledge_version_build_status_unavailable") from error
        if not isinstance(status, OperationStatusV1):
            raise KnowledgeVersionBuildProcessingError("knowledge_version_build_status_invalid")
        return status

    async def _ack_terminal(self, operation_ref: str, state: OperationStateV1) -> None:
        """只把同一构建操作的数据库终态交给受限 broker；失败由标记重试。"""

        acknowledger = self._wake_acknowledger
        if acknowledger is None:
            return
        try:
            await acknowledger.acknowledge(operation_ref=operation_ref, operation_state=state.value)
        except (LocalLauncherFailure, OSError, TypeError, ValueError) as error:
            raise KnowledgeVersionBuildProcessingError("knowledge_version_build_wake_ack_unavailable") from error

    async def _defer_wake(self, operation_ref: str) -> None:
        """反馈在途状态；broker 不可用时保留短间隔的持久补偿。"""

        acknowledger = self._wake_acknowledger
        if acknowledger is None:
            return
        try:
            await acknowledger.defer(operation_ref=operation_ref)
        except (LocalLauncherFailure, OSError, TypeError, ValueError):
            return


class KnowledgeVersionBuildWorkerServiceV1:
    """工作容器核验 broker 密封的构建绑定，再生成进程身份并调用唯一构建运行器。"""

    def __init__(
        self,
        *,
        runner_provider: KnowledgeVersionBuildRunnerProviderPort,
        worker_start_ref_factory: Callable[[], str] | None = None,
        monotonic_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        """注入具名运行器 provider 与密封操作截止所使用的同一单调时钟。

        参数:
            runner_provider（KnowledgeVersionBuildRunnerProviderPort）表示按密封权限创建一次性运行器的端口。
            worker_start_ref_factory（Callable[[], str] | None）表示可选的 UUIDv7 工作器标识来源；
                为空时使用安全随机来源。
            monotonic_ns（Callable[[], int]）表示读取当前单调时刻的函数；生产注入 Linux CLOCK_BOOTTIME，
                仅用于核对 broker 已密封的绝对截止，不能重新派生运行预算。
        """

        ref_factory = _new_uuidv7 if worker_start_ref_factory is None else worker_start_ref_factory
        if not callable(getattr(runner_provider, "open_runner", None)):
            raise TypeError("knowledge_version_build_runner_provider_invalid")
        if not callable(ref_factory) or not callable(monotonic_ns):
            raise TypeError("knowledge_version_build_runtime_identity_factory_invalid")
        self._runner_provider = runner_provider
        self._worker_start_ref_factory = ref_factory
        self._monotonic_ns = monotonic_ns

    async def run(
        self,
        task_input: ImportBuildWorkerInputV1,
    ) -> VectorIndexBuildAttemptRevokeRequestedV1:
        """核对密封任务输入与绝对截止，绑定本次工作器身份并返回撤权请求结果。

        参数:
            task_input（ImportBuildWorkerInputV1）表示宿主 broker 密封并传给一次性工作器的构建输入。

        返回:
            VectorIndexBuildAttemptRevokeRequestedV1: 全部批次完成且写凭据撤销已登记的构建结果。
        """

        if (
            not isinstance(task_input, ImportBuildWorkerInputV1)
            or task_input.operation_kind is not ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD
            or not isinstance(task_input.authority_binding, KnowledgeBuildIdentityContextBindingV1)
        ):
            raise KnowledgeContractError("知识版本构建工作器必须使用固定任务输入")
        expected = task_input.authority_binding
        current_boottime_ns = _require_boottime_ns(self._monotonic_ns())
        deadline_ns = _require_boottime_ns(task_input.operation_deadline_boottime_ns)
        if current_boottime_ns >= deadline_ns:
            raise KnowledgeVersionBuildProcessingError("knowledge_version_build_dispatch_deadline_reached")
        worker_start_ref = _require_uuidv7(
            self._worker_start_ref_factory(),
            failure_code="knowledge_version_build_worker_start_ref_invalid",
        )
        request = BuildAttemptRunRequestV1(
            space_ref=expected.space_ref,
            attempt_ref=expected.attempt_ref,
            worker_start_ref=worker_start_ref,
            deadline=AbsoluteBuildDeadlineV1(monotonic_deadline_ns=deadline_ns),
        )

        try:
            async with self._runner_provider.open_runner(
                authority_binding=expected,
                worker_start_ref=worker_start_ref,
            ) as runner:
                if not callable(getattr(runner, "run", None)):
                    raise KnowledgeVersionBuildProcessingError("knowledge_version_build_runner_unavailable")
                result = await runner.run(request)
        except VectorIndexBuildAttemptFailed as error:
            raise KnowledgeVersionBuildProcessingError(error.failure_code) from error
        except VectorIndexBuildAttemptStateUnknown as error:
            raise KnowledgeVersionBuildProcessingError("vector_build_database_state_unknown") from error
        except VectorIndexBuildRevokeRequestFailed as error:
            raise KnowledgeVersionBuildProcessingError("vector_build_revoke_request_failed") from error
        except (OSError, TypeError, ValueError) as error:
            raise KnowledgeVersionBuildProcessingError("knowledge_version_build_runtime_unavailable") from error

        _require_result_identity(result, identity=expected, worker_start_ref=worker_start_ref)
        return result


def _resolve_initial_binding(
    operation: KnowledgeVersionBuildProcessingRequestV1,
    status: OperationStatusV1,
) -> KnowledgeBuildIdentityContextBindingV1:
    """核对操作绑定及集合、凭据准备回执，未就绪时不创建工作器。"""

    if status.operation_ref != operation.operation_ref:
        raise KnowledgeVersionBuildProcessingError("knowledge_version_build_operation_mismatch")
    if status.command_type is not OperationCommandTypeV1.KNOWLEDGE_VERSION_BUILD:
        raise KnowledgeVersionBuildProcessingError("knowledge_version_build_command_mismatch")
    if status.state is not OperationStateV1.RUNNING or status.space_ref is None:
        raise KnowledgeVersionBuildProcessingError("knowledge_version_build_operation_not_runnable")
    detail = status.status_detail.to_json_object()
    if not {"build_setup_tasks", "knowledge_version", "build_attempt"} <= detail.keys():
        raise KnowledgeVersionBuildProcessingError("knowledge_version_build_identity_incomplete")
    qdrant_tasks = _require_qdrant_setup_succeeded(detail["build_setup_tasks"])
    version = _require_mapping(detail["knowledge_version"])
    attempt = _require_mapping(detail["build_attempt"])
    if version.get("state") != "building" or attempt.get("state") != "running":
        raise KnowledgeVersionBuildProcessingError("knowledge_version_build_operation_not_runnable")
    knowledge_version_ref = _require_uuidv7(
        version.get("knowledge_version_ref"),
        failure_code="knowledge_version_build_identity_incomplete",
    )
    if attempt.get("knowledge_version_ref") != knowledge_version_ref:
        raise KnowledgeVersionBuildProcessingError("knowledge_version_build_identity_mismatch")
    attempt_ref = _require_uuidv7(
        attempt.get("attempt_ref"),
        failure_code="knowledge_version_build_identity_incomplete",
    )
    return KnowledgeBuildIdentityContextBindingV1(
        operation_ref=operation.operation_ref,
        space_ref=status.space_ref,
        knowledge_version_ref=knowledge_version_ref,
        attempt_ref=attempt_ref,
        source_snapshot_ref=_require_digest(
            version.get("source_snapshot_ref"),
            failure_code="knowledge_version_build_identity_incomplete",
        ),
        build_input_digest=_require_digest(
            version.get("build_input_digest"),
            failure_code="knowledge_version_build_identity_incomplete",
        ),
        built_access_revision=int(
            _require_positive_decimal(
                version.get("built_access_revision"),
                failure_code="knowledge_version_build_identity_incomplete",
            )
        ),
        collection_ref=_require_text(
            attempt.get("collection_ref"),
            failure_code="knowledge_version_build_identity_incomplete",
        ),
        writer_credential_ref=_require_uuidv7(
            attempt.get("writer_credential_ref"),
            failure_code="knowledge_version_build_identity_incomplete",
        ),
        credential_expires_at=_require_utc_datetime(
            attempt.get("credential_expires_at"),
            failure_code="knowledge_version_build_identity_incomplete",
        ),
        qdrant_setup_tasks=qdrant_tasks,
        reuse_base=(
            BuildReuseBaseV1.from_object(_require_mapping(attempt["reuse_base"]))
            if "reuse_base" in attempt else None
        ),
    )


def _require_qdrant_setup_succeeded(value: object) -> dict[str, str]:
    """要求集合与凭据的准备均经独立复核，保留历史分步回执。"""

    return _read_qdrant_setup_tasks(value, allow_pending=False)[0]


def _read_qdrant_setup_tasks(value: object, *, allow_pending: bool) -> tuple[dict[str, str], bool]:
    """成功校验和在途判定共用同一任务集合、身份与失败边界。"""

    if not isinstance(value, list) or len(value) not in (1, 2):
        raise KnowledgeVersionBuildProcessingError("build_qdrant_setup_incomplete")
    tasks: dict[str, str] = {}
    pending = False
    combined = False
    allowed_states = {"pending", "running", "succeeded"} if allow_pending else {"succeeded"}
    for item in value:
        row = _require_mapping(item)
        action = row.get("action_code")
        state = row.get("state")
        if (
            not isinstance(action, str) or action not in QDRANT_BUILD_SETUP_ACTION_CODES_V1 or action in tasks
            or row.get("task_type") != OutboxTaskTypeV1.QDRANT_CONTROL.value
            or row.get("retry_pending") is not False
            or row.get("reconciliation_required") is not False
            or ("prepare_collection" in row
                and (action != "writer_credential_issue" or row["prepare_collection"] is not True))
            or state not in allowed_states
        ):
            raise KnowledgeVersionBuildProcessingError("build_qdrant_setup_incomplete")
        tasks[action] = _require_uuidv7(row.get("outbox_ref"), failure_code="build_qdrant_setup_incomplete")
        if row.get("prepare_collection") is True:
            combined = True
        pending |= state != "succeeded"
    required = {"writer_credential_issue"} if combined else QDRANT_BUILD_SETUP_ACTION_CODES_V1
    if tasks.keys() != required:
        raise KnowledgeVersionBuildProcessingError("build_qdrant_setup_incomplete")
    return tasks, pending


def _qdrant_setup_in_progress(status: OperationStatusV1, *, running_only: bool = False) -> bool:
    """区分已领取的正常准备任务和仍在排队的任务。异常和重试沿原故障路径处理。"""

    if status.state is not OperationStateV1.RUNNING:
        return False
    detail = status.status_detail.to_json_object()
    attempt = detail.get("build_attempt")
    if not isinstance(attempt, dict) or attempt.get("state") != "running":
        return False
    try:
        _tasks, pending = _read_qdrant_setup_tasks(detail.get("build_setup_tasks"), allow_pending=True)
    except KnowledgeVersionBuildProcessingError:
        return False
    tasks = detail["build_setup_tasks"]
    return pending and (not running_only or isinstance(tasks, list) and any(
        isinstance(task, dict) and task.get("state") == "running" for task in tasks
    ))


def _require_result_identity(
    result: object,
    *,
    identity: KnowledgeBuildIdentityContextBindingV1,
    worker_start_ref: str,
) -> None:
    """拒绝 provider 返回其他任务或越权声称构建已完成。"""

    if not isinstance(result, VectorIndexBuildAttemptRevokeRequestedV1):
        raise KnowledgeVersionBuildProcessingError("knowledge_version_build_result_invalid")
    claim = result.claim
    if (
        claim.created_operation_ref != identity.operation_ref
        or claim.knowledge_version_ref != identity.knowledge_version_ref
        or claim.identity.space_ref != identity.space_ref
        or claim.identity.attempt_ref != identity.attempt_ref
        or claim.identity.worker_start_ref != worker_start_ref
        or result.revoke_result.state != "revoking"
    ):
        raise KnowledgeVersionBuildProcessingError("knowledge_version_build_result_identity_mismatch")


def _require_dispatched_status(
    status: OperationStatusV1,
    *,
    expected: KnowledgeBuildIdentityContextBindingV1,
) -> None:
    """broker ACK 后只允许同一尝试仍运行或已快速进入撤权。"""

    if (
        status.operation_ref != expected.operation_ref
        or status.command_type is not OperationCommandTypeV1.KNOWLEDGE_VERSION_BUILD
        or status.state is not OperationStateV1.RUNNING
        or status.space_ref != expected.space_ref
    ):
        raise KnowledgeVersionBuildProcessingError("knowledge_version_build_dispatch_status_mismatch")
    detail = status.status_detail.to_json_object()
    version = _require_mapping(detail.get("knowledge_version"))
    attempt = _require_mapping(detail.get("build_attempt"))
    if (
        version.get("knowledge_version_ref") != expected.knowledge_version_ref
        or version.get("source_snapshot_ref") != expected.source_snapshot_ref
        or version.get("build_input_digest") != expected.build_input_digest
        or version.get("built_access_revision") != str(expected.built_access_revision)
        or version.get("state") != "building"
        or attempt.get("attempt_ref") != expected.attempt_ref
        or attempt.get("knowledge_version_ref") != expected.knowledge_version_ref
        or attempt.get("collection_ref") != expected.collection_ref
        or attempt.get("writer_credential_ref") != expected.writer_credential_ref
        or _require_utc_datetime(
            attempt.get("credential_expires_at"),
            failure_code="knowledge_version_build_dispatch_status_mismatch",
        )
        != expected.credential_expires_at
        or attempt.get("state") not in {"running", "revoking"}
    ):
        raise KnowledgeVersionBuildProcessingError("knowledge_version_build_dispatch_status_mismatch")


def _new_uuidv7() -> str:
    """以当前毫秒和密码学随机数生成规范 RFC 9562 UUIDv7。"""

    try:
        return new_uuidv7_v1()
    except ValueError:
        raise KnowledgeVersionBuildProcessingError("knowledge_version_build_clock_invalid") from None


def _require_uuidv7(value: object, *, failure_code: str) -> str:
    """要求值为规范小写 UUIDv7。"""

    try:
        return require_uuidv7_v1(value, field_name=failure_code)
    except KnowledgeContractError:
        raise KnowledgeVersionBuildProcessingError(failure_code) from None


def _require_boottime_ns(value: object) -> int:
    """要求截止与持久化心跳共用稳定正 signed-int64 值域。"""

    if type(value) is not int or not 0 < value <= _SIGNED_INT64_MAX:
        raise KnowledgeVersionBuildProcessingError("knowledge_version_build_boottime_unavailable")
    return value


def _require_mapping(value: object) -> dict[str, object]:
    """把领域层已白名单化的 JSON 对象收窄为文本键字典。"""

    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise KnowledgeVersionBuildProcessingError("knowledge_version_build_identity_incomplete")
    return value


def _require_digest(value: object, *, failure_code: str) -> str:
    """要求带算法前缀的小写 SHA-256。"""

    if not is_sha256_v1(value):
        raise KnowledgeVersionBuildProcessingError(failure_code)
    return value


def _require_positive_decimal(value: object, *, failure_code: str) -> str:
    """要求持久化状态中的正 signed-int64 保持无前导零十进制文本。"""

    if (
        not isinstance(value, str)
        or not value.isascii()
        or not value.isdecimal()
        or value.startswith("0")
        or int(value) > _SIGNED_INT64_MAX
    ):
        raise KnowledgeVersionBuildProcessingError(failure_code)
    return value


def _require_text(value: object, *, failure_code: str) -> str:
    """要求内部数据库标识为非空文本。"""

    if not isinstance(value, str) or not value:
        raise KnowledgeVersionBuildProcessingError(failure_code)
    return value


def _require_utc_datetime(value: object, *, failure_code: str) -> datetime:
    """把持久化状态中的 ISO 时刻收窄为规范 UTC datetime。"""

    if not isinstance(value, str):
        raise KnowledgeVersionBuildProcessingError(failure_code)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise KnowledgeVersionBuildProcessingError(failure_code) from None
    if parsed.tzinfo is None or parsed.utcoffset() != UTC.utcoffset(parsed):
        raise KnowledgeVersionBuildProcessingError(failure_code)
    return parsed.astimezone(UTC)
