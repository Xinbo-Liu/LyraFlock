"""监督原评测容器的 stdin、控制通道与退出；复用原任务身份和截止，不领取或重试后台任务。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from agent_contracts.foundation.exceptions import await_owned_task, create_boundary_task, preserve_boundary_control_flow
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.observability.failure_location import is_failure_location_record_v1, write_failure_location_v1
from knowledge_base.adapters.evaluation.control_channel import serve_evaluation_control_v1
from knowledge_base.adapters.evaluation.execution_host import (
    EvaluationProducerNotReadyV1,
    prepare_evaluation_container_identity_v1,
)
from knowledge_base.adapters.evaluation.host_control import (
    open_evaluation_host_control_v1,
    require_original_evaluation_descriptor_v1,
)
from knowledge_base.adapters.evaluation.postgres_lifecycle import (
    EvaluationPostgresLease,
    acquire_evaluation_postgres_lease_async,
    close_evaluation_postgres_lease,
    finish_evaluation_postgres_lease,
)
from knowledge_base.adapters.execution._docker_attach import start_evaluation_docker_attach_v1
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.evaluation.ending import EvaluationExecutionReceiptV1, EvaluationRunResourceObservationV1
from knowledge_base.evaluation.execution_input import EvaluationRunDescriptorV1
from runtime_control.container_identity import is_full_docker_container_id_v1
from runtime_control.docker import (
    DockerContainerSpecV1,
    DockerExecutionGuardV1,
    PosixBoundedDockerExecutorV1,
)


@dataclass(frozen=True, slots=True)
class EvaluationContainerObservationV1:
    """Docker 核定的退出或从未启动事实；未启动时没有进程起止与退出码。"""

    started_at: datetime | None
    finished_at: datetime | None
    exit_code: int | None
    out_of_memory: bool
    created_at: datetime | None = None


def read_evaluation_container_observation_v1(
    executor: PosixBoundedDockerExecutorV1, container_id: str,
) -> EvaluationContainerObservationV1:
    """精确 inspect 原完整 ID；严格区分从未启动与实际退出，运行中或含糊状态均拒绝。"""
    from json import loads

    if not is_full_docker_container_id_v1(container_id):
        raise KnowledgeContractError("evaluation_container_identity_invalid")
    result = executor.run((str(executor.docker_binary_v1), "inspect", container_id), 30, True)
    rows = loads(result.stdout)
    if result.stderr or not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise KnowledgeContractError("evaluation_container_exit_unknown")
    row = rows[0]
    state = row.get("State")
    if (row.get("Id") != container_id or not isinstance(state, dict)
            or state.get("Status") not in {"created", "exited"}
            or state.get("Running") is not False or state.get("Pid") != 0 or state.get("Dead") is not False
            or type(state.get("ExitCode")) is not int or not 0 <= state["ExitCode"] <= 255
            or type(state.get("OOMKilled")) is not bool):
        raise KnowledgeContractError("evaluation_container_exit_unknown")
    if state["Status"] == "created":
        if (state.get("StartedAt") != "0001-01-01T00:00:00Z"
                or state.get("FinishedAt") != "0001-01-01T00:00:00Z"
                or state["ExitCode"] != 0 or state["OOMKilled"] or row.get("RestartCount") != 0
                or state.get("Paused") is not False or state.get("Restarting") is not False):
            raise KnowledgeContractError("evaluation_container_exit_unknown")
        try:
            created = datetime.fromisoformat(row["Created"])
            if created.tzinfo is None or created > datetime.now(UTC):
                raise ValueError("creation time invalid")
        except (ValueError, TypeError, KeyError):
            raise KnowledgeContractError("evaluation_container_exit_unknown") from None
        return EvaluationContainerObservationV1(None, None, None, False, created.astimezone(UTC))
    try:
        if state.get("StartedAt") == "0001-01-01T00:00:00Z":
            raise ValueError("process has no start time")
        started = datetime.fromisoformat(state["StartedAt"])
        finished = datetime.fromisoformat(state["FinishedAt"])
        if started.tzinfo is None or finished.tzinfo is None:
            raise ValueError("container timestamps require timezone")
        started, finished = started.astimezone(UTC), finished.astimezone(UTC)
    except (ValueError, TypeError, KeyError):
        raise KnowledgeContractError("evaluation_container_exit_unknown") from None
    if finished < started:
        raise KnowledgeContractError("evaluation_container_exit_unknown")
    return EvaluationContainerObservationV1(started, finished, state["ExitCode"], state["OOMKilled"])


def form_unstarted_evaluation_receipt_v1(
    result: Mapping[str, object], actual: EvaluationContainerObservationV1, *, task: OneShotTaskInputV1,
    artifact_digest: str, environment_profile: str,
) -> EvaluationExecutionReceiptV1:
    """将原空运行与独立 Docker 观察组成失败回执；没有启动时间、退出码或资源数值。"""
    if (set(result) != {"descriptor", "metadata", "dataset_identity_digest"}
            or not isinstance(result["descriptor"], dict) or not isinstance(result["metadata"], dict)
            or not isinstance(result["dataset_identity_digest"], str)):
        raise KnowledgeContractError("evaluation_unstarted_run_conflict")
    descriptor = EvaluationRunDescriptorV1.from_object(result["descriptor"])
    metadata = result["metadata"]
    require_original_evaluation_descriptor_v1(descriptor, task, artifact_digest)
    if (not isinstance(metadata.get("execution_finished_at"), str)
            or not isinstance(metadata.get("policy_digest"), str)):
        raise KnowledgeContractError("evaluation_unstarted_run_conflict")
    receipt = EvaluationExecutionReceiptV1(run_ref=task.outbox_ref,
        target_identity_digest=descriptor.target.evaluation_target_identity_digest,
        definition_digest=descriptor.definition_digest, dataset_identity_digest=result["dataset_identity_digest"],
        policy_digest=str(metadata["policy_digest"]), result_kind="failed_infrastructure", producer_exit_code=None,
        cleanup_status="clean", environment_profile=environment_profile, started_at=None,
        finished_at=datetime.fromisoformat(str(metadata["execution_finished_at"])), resources=None,
        failure_stage="input_load", failure_code="environment_mismatch")
    require_evaluation_run_exit_v1(metadata, receipt, actual)
    return receipt


def form_exited_evaluation_receipt_v1(
    result: Mapping[str, object], actual: EvaluationContainerObservationV1, *, task: OneShotTaskInputV1,
    artifact_digest: str, environment_profile: str,
) -> EvaluationExecutionReceiptV1:
    """以原结束记录和实际退出组成回执；清理事实由调用宿主证明后才能发布。"""
    if (set(result) != {"descriptor", "metadata", "dataset_identity_digest"}
            or not isinstance(result["descriptor"], dict) or not isinstance(result["metadata"], dict)
            or not isinstance(result["dataset_identity_digest"], str)
            or actual.started_at is None or actual.finished_at is None or actual.exit_code is None):
        raise KnowledgeContractError("evaluation_execution_exit_conflict")
    descriptor = EvaluationRunDescriptorV1.from_object(result["descriptor"])
    require_original_evaluation_descriptor_v1(descriptor, task, artifact_digest)
    metadata = result["metadata"]
    resources = metadata.get("resources")
    if resources is not None and not isinstance(resources, dict):
        raise KnowledgeContractError("evaluation_resource_measurement_invalid")
    failed = actual.exit_code != 0 or actual.out_of_memory or metadata.get("failure_code") is not None
    canceled = metadata.get("failure_code") == "evaluation_canceled"
    receipt = EvaluationExecutionReceiptV1(run_ref=descriptor.run_ref,
        target_identity_digest=descriptor.target.evaluation_target_identity_digest,
        definition_digest=descriptor.definition_digest, dataset_identity_digest=result["dataset_identity_digest"],
        policy_digest=str(metadata.get("policy_digest")),
        result_kind="canceled" if canceled else "failed_infrastructure" if failed else "completed",
        producer_exit_code=actual.exit_code, cleanup_status="clean", environment_profile=environment_profile,
        started_at=actual.started_at, finished_at=actual.finished_at,
        resources=None if resources is None else EvaluationRunResourceObservationV1.from_object(resources),
        failure_stage="operator_cancel" if canceled else "execution" if failed else None,
        failure_code="operator_canceled" if canceled else (
            "resource_exhausted" if actual.out_of_memory else "evaluation_process_crashed") if failed else None)
    require_evaluation_run_exit_v1(metadata, receipt, actual)
    return receipt


def require_evaluation_run_exit_v1(
    metadata: Mapping[str, object], receipt: EvaluationExecutionReceiptV1, actual: EvaluationContainerObservationV1,
) -> None:
    """独立读回控制记录与 Docker，不能从生产者写出的通过字段推导执行成功。"""
    if (set(metadata) != {"run_ref", "target_identity_digest", "definition_digest", "policy_digest",
                          "execution_finished_at", "failure_code", "resources"}
            or metadata["run_ref"] != receipt.run_ref
            or metadata["target_identity_digest"] != receipt.target_identity_digest
            or metadata["definition_digest"] != receipt.definition_digest
            or metadata["policy_digest"] != receipt.policy_digest
            or metadata["resources"] != (None if receipt.resources is None else receipt.resources.to_object())):
        raise KnowledgeContractError("evaluation_execution_exit_conflict")
    ended = metadata["execution_finished_at"]
    if not isinstance(ended, str):
        raise KnowledgeContractError("evaluation_observations_not_finished")
    observed_end = datetime.fromisoformat(ended)
    if observed_end.tzinfo is None:
        raise KnowledgeContractError("evaluation_execution_exit_conflict")
    if receipt.started_at is None:
        if (actual.started_at is not None or actual.finished_at is not None or actual.exit_code is not None
                or actual.out_of_memory or actual.created_at is None or metadata["resources"] is not None
                or metadata["failure_code"] != "evaluation_preparation_failed"
                or observed_end != receipt.finished_at
                or not actual.created_at <= observed_end <= datetime.now(UTC)):
            raise KnowledgeContractError("evaluation_execution_exit_conflict")
        return
    if ((actual.started_at, actual.finished_at, actual.exit_code) != (
            receipt.started_at, receipt.finished_at, receipt.producer_exit_code)
            or actual.started_at is None or actual.finished_at is None):
        raise KnowledgeContractError("evaluation_execution_exit_conflict")
    if (observed_end.tzinfo is None or observed_end < actual.started_at or observed_end > datetime.now(UTC)
            or (receipt.result_kind == "completed" and observed_end > actual.finished_at)):
        raise KnowledgeContractError("evaluation_execution_exit_conflict")
    if receipt.result_kind == "completed" and (metadata["failure_code"] is not None or actual.out_of_memory):
        raise KnowledgeContractError("evaluation_execution_exit_conflict")
    if receipt.result_kind == "canceled" and metadata["failure_code"] != "evaluation_canceled":
        raise KnowledgeContractError("evaluation_execution_exit_conflict")
    if (receipt.result_kind == "failed_infrastructure" and actual.exit_code == 0 and not actual.out_of_memory
            and metadata["failure_code"] is None):
        raise KnowledgeContractError("evaluation_execution_exit_conflict")


def stop_evaluation_container_v1(executor: PosixBoundedDockerExecutorV1, container_id: str) -> None:
    """只停止原完整 ID；Docker 客户端退出不能替代容器终止，失败留给原任务对账。"""
    if not is_full_docker_container_id_v1(container_id):
        raise KnowledgeContractError("evaluation_container_identity_invalid")
    executor.run((str(executor.docker_binary_v1), "stop", "--timeout", "10", container_id), 30, True)


def write_evaluation_failure_location_v1(executor: PosixBoundedDockerExecutorV1, container_id: str) -> None:
    """原容器退出后、回收前只转发最后一条严格位置；坏行跳过，日志读取失败不改变业务失败结果。"""
    try:
        _stdout, stderr = executor.read_output(container_id, maximum_stream_bytes=65_536)
        for line in reversed(stderr.splitlines()):
            try:
                value = loads_strict_json(line)
            except ValueError:
                continue
            if is_failure_location_record_v1(value):
                sys.stderr.write(json.dumps(value) + "\n")
                break
    except Exception:
        pass


class PosixEvaluationExecutionV1:
    """仅监督一个已创建容器；父引擎保有唯一 owner、完整容器 ID、结果目录与最终清理职责。"""

    def __init__(self, *, task: OneShotTaskInputV1, paths: DeploymentPathsV1,
                 executor: PosixBoundedDockerExecutorV1, spec: DockerContainerSpecV1, container_id: str,
                 control_directory: Path, implementation_artifact_digest: str,
                 cleanup_secrets: Callable[[], None], publish: Callable[[EvaluationExecutionReceiptV1], None]) -> None:
        self.task, self.paths, self.executor, self.spec = task, paths, executor, spec
        self.container_id, self.control_directory = container_id, control_directory
        self.artifact = implementation_artifact_digest
        self._cleanup, self._publish = cleanup_secrets, publish
        self._loop: asyncio.AbstractEventLoop | None = None
        self._running: asyncio.Task[None] | None = None
        self._stop, self.finished = threading.Event(), threading.Event()
        self.failure_code: str | None = None
        self._thread = threading.Thread(target=self._thread_main, name="kb-evaluation-" + task.outbox_ref, daemon=True)

    def start(self) -> None:
        """返回后仍由原引擎观察实际状态；不以线程启动或控制连接建立宣称评测完成。"""
        self._thread.start()

    def close(self) -> None:
        """终止原监督协程并等待其私有管道退出，禁止在清理目录时遗留写入者。"""
        self._stop.set()
        if self._thread.ident is None:
            return
        loop, running = self._loop, self._running
        if loop is not None and running is not None and not loop.is_closed():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(running.cancel)
        self._thread.join(65)
        if self._thread.is_alive():
            raise KnowledgeContractError("evaluation_control_cleanup_unknown")

    def _thread_main(self) -> None:
        """异常只记录脱敏位置和固定原因，避免默认 traceback 泄露任务或模型输入。"""
        try:
            asyncio.run(self._run())
        except BaseException as error:
            write_failure_location_v1(error)
            self.failure_code = "evaluation_execution_requires_reconciliation"
        finally:
            self.finished.set()

    async def _run(self) -> None:
        """同一根任务内完成准备、实际 stdin 交付、结果读取和会话释放；从不产生第二次模型执行。"""
        self._loop, self._running = asyncio.get_running_loop(), asyncio.current_task()
        if self._stop.is_set():
            return
        read_fd, lifetime_fd = os.pipe2(os.O_CLOEXEC)
        guard = DockerExecutionGuardV1(self.task.profile_deadline_boottime_ns, (read_fd,))
        attached: asyncio.subprocess.Process | None = None
        exited = False
        postgres_lease: EvaluationPostgresLease | None = None
        primary_failure: BaseException | None = None

        def revoke() -> None:
            """关闭一次管道使原 Docker 等待退出；读取端只在所有调用退出后关闭，防止 FD 复用。"""
            nonlocal lifetime_fd
            if lifetime_fd >= 0:
                os.close(lifetime_fd)
                lifetime_fd = -1

        async def guarded_call(function: Callable[..., object], **arguments: object) -> object:
            """取消协程时先撤销原执行预算，再等待实际工作线程退出后关闭其读取端。"""
            pending = create_boundary_task(asyncio.to_thread(function, **arguments))
            try:
                return await asyncio.shield(pending)
            except asyncio.CancelledError as cancellation:
                revoke()
                try:
                    await await_owned_task(pending)
                except BaseException:
                    if not pending.done():
                        raise
                failure = None if pending.cancelled() else pending.exception()
                if failure is not None:
                    raise BaseExceptionGroup("evaluation_guarded_operation_failed", [cancellation, failure]) from None
                raise cancellation

        try:
            from knowledge_base.adapters.evaluation.execution_host import PreparedEvaluationContainerIdentityV1

            postgres_lease = await acquire_evaluation_postgres_lease_async(self.paths, self.container_id)

            prepared = await guarded_call(prepare_evaluation_container_identity_v1,
                executor=self.executor, spec=self.spec, container_id=self.container_id,
                deployment_paths=self.paths, guard=guard)
            assert isinstance(prepared, PreparedEvaluationContainerIdentityV1)
            remaining = (self.task.profile_deadline_boottime_ns - time.clock_gettime_ns(time.CLOCK_BOOTTIME)) / 1e9
            if remaining <= 0:
                raise TimeoutError
            async with open_evaluation_host_control_v1(self.paths) as control:
                async with asyncio.timeout(remaining):
                    descriptor = await control.prepare(self.task, paths=self.paths,
                                                       implementation_artifact_digest=self.artifact)
                try:
                    remaining = (self.task.profile_deadline_boottime_ns
                                 - time.clock_gettime_ns(time.CLOCK_BOOTTIME)) / 1e9
                    async with asyncio.timeout(max(0, remaining)), serve_evaluation_control_v1(
                        self.control_directory, control, require_peer=prepared.require_control_peer,
                    ):
                        attached = await start_evaluation_docker_attach_v1(self.executor, self.container_id)
                        assert attached.stdin is not None
                        while True:
                            if attached.returncode is not None:
                                raise KnowledgeContractError("evaluation_producer_exited_before_input")
                            try:
                                installation = await guarded_call(prepared.execution_installation)
                                break
                            except EvaluationProducerNotReadyV1:
                                await asyncio.sleep(0.05)
                        assert isinstance(installation, dict)
                        attached.stdin.write(descriptor.canonical_bytes(execution_installation=installation))
                        await attached.stdin.drain()
                        attached.stdin.close()
                        await attached.wait()
                except (Exception, asyncio.CancelledError):
                    revoke()
                    await asyncio.to_thread(stop_evaluation_container_v1, self.executor, self.container_id)
                actual = await asyncio.to_thread(
                    read_evaluation_container_observation_v1, self.executor, self.container_id)
                if actual.started_at is None or actual.finished_at is None:
                    raise KnowledgeContractError("evaluation_preparation_failed")
                exited = True
                if actual.exit_code != 0:
                    await asyncio.to_thread(write_evaluation_failure_location_v1, self.executor, self.container_id)
                metadata = await control.handle({"action": "status"})
                if metadata.get("execution_finished_at") is None:
                    # 容器崩溃、原预算耗尽或尚未进入执行时，也能结束预先登记的同一运行。
                    # 不补造资源观测，不重新执行缺失轴，不把失败标作待内容评阅。
                    await control.handle({"action": "finish", "failure_code": "evaluation_execution_failed",
                                          "resources": None})
                    metadata = await control.handle({"action": "status"})
            # 原 Unix 客户端、服务和控制适配器均已关闭，私有挂载空间已随实际容器进程退出。
            self.control_directory.rmdir()
            await asyncio.to_thread(self._cleanup)
            if metadata.get("policy_digest") != control.policy_digest:
                raise KnowledgeContractError("evaluation_execution_exit_conflict")
            receipt = form_exited_evaluation_receipt_v1(
                {"descriptor": descriptor.to_object(), "metadata": metadata,
                 "dataset_identity_digest": control.dataset_identity_digest or ""}, actual,
                task=self.task, artifact_digest=self.artifact,
                environment_profile="isolated_test" if self.paths.approved_root is not None else "production")
            assert postgres_lease is not None
            await finish_evaluation_postgres_lease(postgres_lease)
            await asyncio.to_thread(self._publish, receipt)
        except BaseException as error:
            primary_failure = error
            raise
        finally:
            # 先撤销原执行预算，使仍在工作线程中的 guarded Docker 调用也退出。
            revoke()
            async def finish() -> None:
                """依次回收原容器、attach、租约和预算读取端，并保留各阶段实际失败。"""
                failures: list[BaseException] = []
                try:
                    if not exited:
                        await asyncio.to_thread(stop_evaluation_container_v1, self.executor, self.container_id)
                except BaseException as error:
                    failures.append(error)
                try:
                    if attached is not None and attached.returncode is None:
                        if attached.stdin is not None:
                            attached.stdin.close()
                        with suppress(ProcessLookupError):
                            attached.kill()
                        async with asyncio.timeout(5):
                            await attached.wait()
                except BaseException as error:
                    failures.append(error)
                try:
                    if postgres_lease is not None:
                        await close_evaluation_postgres_lease(postgres_lease)
                except BaseException as error:
                    failures.append(error)
                try:
                    os.close(read_fd)
                except BaseException as error:
                    failures.append(error)
                if len(failures) == 1 and not isinstance(failures[0], asyncio.CancelledError):
                    raise failures[0]
                if failures:
                    # 显式保存清理取消，避免任务取消态替换原异常对象及其原因。
                    raise BaseExceptionGroup("evaluation_resource_cleanup_failed", failures) from None

            cleanup = create_boundary_task(finish())
            try:
                await await_owned_task(cleanup)
            except BaseException as cleanup_error:
                cleanup_failure = cleanup_error if cleanup.cancelled() else cleanup.exception()
                if cleanup_failure is not None:
                    if primary_failure is not None:
                        raise BaseExceptionGroup(
                            "evaluation_finalization_failed", [primary_failure, cleanup_error],
                        ) from (cleanup_failure if cleanup_failure is not cleanup_error else None)
                    if cleanup_failure is not cleanup_error:
                        raise cleanup_error from cleanup_failure
                    raise
                if primary_failure is None or preserve_boundary_control_flow(primary_failure) is None:
                    raise
