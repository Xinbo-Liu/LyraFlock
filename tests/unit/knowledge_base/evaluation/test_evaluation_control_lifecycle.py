"""评测控制执行权、期限、目录与监听资源回收及退出事实。"""

import asyncio
import errno
import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_EVALUATION_CONTROL_HELPER_PATH
from agent_contracts.knowledge.context import KnowledgeCallerDeadlineV1
from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from agent_contracts.observability.failure_location import failure_location_record_v1
from knowledge_base.adapters.evaluation import (
    calibration_host,
    execution_host,
    host_control,
    host_execution,
    postgres_lifecycle,
)
from knowledge_base.adapters.evaluation.control_channel import (
    EVALUATION_CONTROL_DIRECTORY_V1,
    EvaluationControlEndpointV1,
)
from knowledge_base.adapters.evaluation.host_execution import (
    EvaluationContainerObservationV1,
    read_evaluation_container_observation_v1,
    require_evaluation_run_exit_v1,
    stop_evaluation_container_v1,
)
from knowledge_base.adapters.execution import _posix_unix_stream as transport
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1, DeploymentPathsV1
from knowledge_base.domain.evaluation.evaluation_target import EvaluationExecutionPurposeV1
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.evaluation.ending import EvaluationExecutionReceiptV1, EvaluationRunResourceObservationV1
from knowledge_base.evaluation.execution_input import EvaluationAuthoritySourceV1, EvaluationRunDescriptorV1
from runtime_control.docker import (
    DockerContainerSpecV1,
    DockerExecutionGuardV1,
    PosixBoundedDockerExecutorV1,
)
from tests.unit.knowledge_base.agent_tools.query_support import _NOW
from tests.unit.knowledge_base.evaluation._evaluation_aggregation_test_support import _policy, _target
from tests.unit.knowledge_base.evaluation._evaluation_dataset_test_support import (
    _model_binding,
    _ref,
    _stored_definition,
)


@pytest.mark.skipif(os.name != "posix", reason="校准宿主使用 Linux 管道、目录句柄和单调时钟")
@pytest.mark.parametrize(("purpose", "failure"), (
    *((EvaluationExecutionPurposeV1.CALIBRATION_COLLECT, failure) for failure in (
        None, "attach", "exit", "oom", "incomplete", "status_shape",
        "cleanup_verify", "cleanup_remove", "attach_pending",
    )),
    (EvaluationExecutionPurposeV1.CALIBRATION_REPLAY, None),
))
def test_calibration_phase_success_keeps_probe_channel_quiet_and_failure_retains_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    purpose: EvaluationExecutionPurposeV1, failure: str | None,
) -> None:
    """阶段成功保持静默；失败保留诊断或私有输入，并始终回收本次 attach 子进程。"""
    directory = tmp_path / "execution"
    events: list[str] = []
    needs_reaping = failure in {"cleanup_verify", "cleanup_remove", "attach_pending"}
    primary = RuntimeError("pre_input_failed")
    cleanup_error = RuntimeError("identity_not_verified")
    owned_process: asyncio.subprocess.Process | None = None

    @contextmanager
    def parent(_path: Path, **_kwargs: object) -> Iterator[tuple[SimpleNamespace, str]]:
        """只替代 root 路径准入，目录创建、身份回读和逐项清理仍操作真实临时目录。"""
        descriptor = os.open(tmp_path, os.O_RDONLY)
        try:
            yield SimpleNamespace(descriptor=descriptor), directory.name
        finally:
            os.close(descriptor)

    @asynccontextmanager
    async def socket_channel(*_args: object, **_kwargs: object) -> AsyncIterator[None]:
        """替代控制 socket，阶段仍核对生产者退出及原控制状态。"""
        yield

    spec = SimpleNamespace(image_reference="image", labels={"outbox_ref": _ref(700)},
        exclusive_label_namespaces=(), inherited_image_label_fields=(),
        network_plan=SimpleNamespace(network_addresses=()))
    report = {"sample_results": [{"sample_ref": _ref(701), "status": "sufficient"}]}
    status: dict[str, object] = {"completed": failure != "incomplete", "result": {"observed": True}, "report": report}
    if failure == "status_shape":
        status["unexpected"] = True
    control = SimpleNamespace(handle=AsyncMock(return_value=status))
    process = SimpleNamespace(returncode=None,
        stdin=SimpleNamespace(write=lambda _raw: None, drain=AsyncMock(), close=lambda: None))

    async def completed_attach() -> int:
        returncode = int(failure == "attach")
        process.returncode = returncode
        return returncode

    process.wait = completed_attach

    async def attach(*_args: object) -> object:
        nonlocal owned_process
        if not needs_reaping:
            return process
        # 实际子进程不会因替身 Docker 的停止成功而退出，必须由其本地所有者回收。
        owned_process = await asyncio.create_subprocess_exec(
            sys.executable, "-B", "-c", "import time; time.sleep(60)",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        return owned_process

    def installation() -> dict[str, object]:
        if needs_reaping:
            raise primary
        return {}

    def verify(*_args: object, **_kwargs: object) -> None:
        events.append("verified")
        if failure == "cleanup_verify":
            raise cleanup_error

    def remove(_container: str) -> bool:
        events.append("removed")
        return failure != "cleanup_remove"

    def prepare(*_args: object) -> object:
        (directory / "policy").write_bytes(b"private-input")
        return spec

    prepared = SimpleNamespace(execution_installation=installation, require_control_peer=lambda _pid: None)
    executor = SimpleNamespace(
        require_image_volume_targets_covered=lambda _spec: None,
        run_guarded=lambda *_args, **_kwargs: subprocess.CompletedProcess(
            ("docker", "create"), 0, stdout="a" * 64 + "\n", stderr=""),
        connect_secondary_networks=lambda *_args: None,
        verify_owned_container_identity=verify,
        remove_and_require_absent=remove,
    )
    monkeypatch.setattr(calibration_host, "_prepare_spec", prepare)
    monkeypatch.setattr(calibration_host, "evaluation_policy_source_v1", lambda *_args: directory / "policy")
    monkeypatch.setattr(calibration_host, "evaluation_installed_configuration_v1", lambda *_args: {
        "read_only_sources": {str(EVALUATION_CONTROL_DIRECTORY_V1): str(directory / "control")},
    })
    monkeypatch.setattr(calibration_host, "open_trusted_root_parent_v1", parent)
    monkeypatch.setattr(calibration_host, "require_root_tmpfs_directory_v1", lambda *_args: None)
    monkeypatch.setattr(calibration_host, "evaluation_create_command_v1", lambda *_args: ("docker", "create"))
    monkeypatch.setattr(calibration_host, "prepare_evaluation_container_identity_v1", lambda *_args: prepared)
    monkeypatch.setattr(calibration_host, "serve_evaluation_control_v1", socket_channel)
    monkeypatch.setattr(calibration_host, "start_evaluation_docker_attach_v1", attach)
    monkeypatch.setattr(calibration_host, "read_evaluation_container_observation_v1", lambda *_args:
        EvaluationContainerObservationV1(_NOW, _NOW + timedelta(seconds=1), int(failure == "exit"), failure == "oom"))
    monkeypatch.setattr(calibration_host, "write_evaluation_failure_location_v1",
                        lambda *_args: events.append("failure"))
    monkeypatch.setattr(calibration_host, "stop_evaluation_container_v1", lambda *_args: events.append("stopped"))
    # 只隔离 Docker、控制端与已由其他用例验证的描述符序列化；阶段执行和退出门禁保持原实现。
    phase = calibration_host._execute_phase(
        {}, cast(DeploymentPathsV1, SimpleNamespace(approved_root=tmp_path)),
        cast(host_control.EvaluationHostControlV1, control),
        cast(EvaluationRunDescriptorV1, SimpleNamespace(run_ref=_ref(700), purpose=purpose,
            canonical_bytes=lambda **_kwargs: b"descriptor")),
        b"policy", "image", cast(PosixBoundedDockerExecutorV1, executor),
        time.clock_gettime_ns(time.CLOCK_BOOTTIME) + 20_000_000_000,
    )
    async def scenario() -> None:
        try:
            if failure is None:
                assert await phase == {"observed": True}
            elif failure == "attach_pending":
                with pytest.raises(RuntimeError) as failed_input:
                    await phase
                assert failed_input.value is primary
            elif needs_reaping:
                with pytest.raises(ExceptionGroup) as failed_cleanup:
                    await phase
                assert failed_cleanup.value.exceptions[0] is primary
                if failure == "cleanup_verify":
                    assert failed_cleanup.value.exceptions[1] is cleanup_error
                else:
                    assert str(failed_cleanup.value.exceptions[1]) == "calibration_container_cleanup_failed"
            else:
                with pytest.raises(KnowledgeContractError, match="calibration_execution_failed"):
                    await phase
            assert owned_process is None or owned_process.returncode == -signal.SIGKILL
        finally:
            if owned_process is not None:
                if owned_process.returncode is None:
                    owned_process.kill()
                await asyncio.wait_for(owned_process.communicate(), 3)

    asyncio.run(scenario())
    captured = capsys.readouterr()
    assert captured.out == ""
    if failure is None or needs_reaping:
        assert captured.err == ""
    else:
        assert json.loads(captured.err) == {"calibration_phase": purpose.value,
            "execution_completed": failure != "incomplete", "report": report}
    expected = ["verified"] if failure == "cleanup_verify" else ["verified", "stopped", "removed"]
    assert events == (["failure"] if failure == "exit" else []) + expected
    if failure in {"cleanup_verify", "cleanup_remove"}:
        assert (directory / "policy").read_bytes() == b"private-input"
    else:
        assert not directory.exists()


@pytest.mark.skipif(os.name != "posix", reason="需要真实撤销管道与工作线程验证退出顺序")
@pytest.mark.parametrize(("host", "fails", "recovered_count", "cancel_cleanup"), (
    ("evaluation", False, 0, False), ("evaluation", True, 0, False),
    ("calibration", False, 0, False), ("calibration", True, 0, False),
    ("calibration_create", False, 1, False), ("calibration_create", True, 1, False),
    ("calibration_create", False, 0, False), ("calibration_create", False, 2, False),
    ("evaluation", False, 0, True), ("calibration_create", False, 1, True),
))
def test_evaluation_host_repeated_cancellation_waits_for_revoked_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: str, fails: bool, recovered_count: int, cancel_cleanup: bool,
) -> None:
    """重复取消仍等待原线程及顺序清理；create 应答未知时，只回收核对为本次唯一实例的容器。"""
    released = Event()
    cleanup_released = Event()
    events: list[str] = []
    guards: list[DockerExecutionGuardV1] = []
    failure = RuntimeError("owned preparation failed")
    directory = tmp_path / "execution"

    async def scenario() -> None:
        started, revoked, cleaning = asyncio.Event(), asyncio.Event(), asyncio.Event()
        loop = asyncio.get_running_loop()

        def wait_for_cleanup() -> None:
            if cancel_cleanup:
                loop.call_soon_threadsafe(cleaning.set)
                assert cleanup_released.wait(5), "test did not release the cleanup worker"

        def prepare(*_args: object, **_kwargs: object) -> object:
            loop.call_soon_threadsafe(started.set)
            assert os.read(guards[0].lifecycle_descriptors[0], 1) == b""
            loop.call_soon_threadsafe(revoked.set)
            assert released.wait(5), "test did not release the revoked worker"
            events.append("worker_finished")
            if fails:
                raise failure
            if host == "calibration_create":
                return subprocess.CompletedProcess(("docker", "create"), 0, stdout="a" * 64 + "\n", stderr="")
            return object()

        def guard(deadline: int, descriptors: tuple[int, ...]) -> DockerExecutionGuardV1:
            value = DockerExecutionGuardV1(deadline, descriptors)
            guards.append(value)
            return value

        paths = cast(DeploymentPathsV1, SimpleNamespace(approved_root=tmp_path))
        executor = cast(PosixBoundedDockerExecutorV1, object())
        task: asyncio.Task[object]
        if host == "evaluation":
            def stop(*_args: object) -> None:
                wait_for_cleanup()
                events.append("cleanup")

            to_thread = asyncio.to_thread

            async def run_thread(function: Callable[..., object], *args: object, **kwargs: object) -> object:
                # 无清理取消时直接记录停止；准备与被取消的清理均使用真实工作线程和撤销管道。
                if function is stop and not cancel_cleanup:
                    stop(*args)
                    return None
                return await to_thread(function, *args, **kwargs)

            monkeypatch.setattr(asyncio, "to_thread", run_thread)
            monkeypatch.setattr(host_execution, "DockerExecutionGuardV1", guard)
            monkeypatch.setattr(host_execution, "prepare_evaluation_container_identity_v1", prepare)
            monkeypatch.setattr(host_execution, "acquire_evaluation_postgres_lease_async", AsyncMock(return_value=None))
            monkeypatch.setattr(host_execution, "stop_evaluation_container_v1", stop)
            execution = host_execution.PosixEvaluationExecutionV1(
                task=cast(OneShotTaskInputV1, SimpleNamespace(
                    outbox_ref=_ref(700), profile_deadline_boottime_ns=10**12,
                )),
                paths=paths, executor=executor, spec=cast(DockerContainerSpecV1, object()), container_id="a" * 64,
                control_directory=directory, implementation_artifact_digest="sha256:" + "a" * 64,
                cleanup_secrets=lambda: None, publish=lambda _receipt: None,
            )
            task = asyncio.create_task(execution._run())
        else:
            @contextmanager
            def parent(_path: Path, **_kwargs: object) -> Iterator[tuple[SimpleNamespace, str]]:
                descriptor = os.open(tmp_path, os.O_RDONLY)
                try:
                    yield SimpleNamespace(descriptor=descriptor), directory.name
                finally:
                    os.close(descriptor)

            rmdir = Path.rmdir

            def remove(path: Path) -> None:
                if path == directory:
                    events.append("cleanup")
                rmdir(path)

            monkeypatch.setattr(Path, "rmdir", remove)
            monkeypatch.setattr(calibration_host, "DockerExecutionGuardV1", guard)
            monkeypatch.setattr(calibration_host, "_prepare_spec", prepare)
            monkeypatch.setattr(calibration_host, "evaluation_policy_source_v1", lambda *_args: directory / "policy")
            monkeypatch.setattr(calibration_host, "evaluation_installed_configuration_v1", lambda *_args: {
                "read_only_sources": {str(EVALUATION_CONTROL_DIRECTORY_V1): str(directory / "control")},
            })
            monkeypatch.setattr(calibration_host, "open_trusted_root_parent_v1", parent)
            monkeypatch.setattr(calibration_host, "require_root_tmpfs_directory_v1", lambda *_args: None)
            if host == "calibration_create":
                spec = SimpleNamespace(image_reference="image", labels={"outbox_ref": _ref(700)},
                    exclusive_label_namespaces=(), inherited_image_label_fields=(),
                    network_plan=SimpleNamespace(network_addresses=()))

                def find_container(*, image_reference: str, labels: object) -> tuple[str, ...]:
                    assert image_reference == spec.image_reference and labels == spec.labels
                    events.append("container_reconciled")
                    return ("a" * 64, "b" * 64)[:recovered_count]

                def verify(container_id: str, **_kwargs: object) -> None:
                    assert container_id == "a" * 64
                    events.append("container_verified")

                def remove_container(container_id: str) -> bool:
                    assert container_id == "a" * 64
                    wait_for_cleanup()
                    events.append("container_removed")
                    return True

                executor = cast(PosixBoundedDockerExecutorV1, SimpleNamespace(
                    require_image_volume_targets_covered=lambda _spec: None, run_guarded=prepare,
                    find_owned_container_ids=find_container,
                    verify_owned_container_identity=verify, remove_and_require_absent=remove_container,
                ))
                monkeypatch.setattr(calibration_host, "_prepare_spec", lambda *_args: spec)
                monkeypatch.setattr(calibration_host, "evaluation_create_command_v1",
                                    lambda *_args: ("docker", "create"))
                monkeypatch.setattr(calibration_host, "stop_evaluation_container_v1", lambda *_args: None)
            task = asyncio.create_task(calibration_host._execute_phase(
                {}, paths, cast(host_control.EvaluationHostControlV1, object()),
                cast(EvaluationRunDescriptorV1, SimpleNamespace(run_ref=_ref(700), purpose=object())),
                b"policy", "image", executor, 10**12,
            ))
        try:
            await started.wait()
            task.cancel("first_cancel")
            await revoked.wait()
            task.cancel("preparation_cancel")
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert events == []
        finally:
            released.set()
            if cancel_cleanup:
                try:
                    await asyncio.wait_for(cleaning.wait(), 2)
                    task.cancel("cleanup_cancel")
                    await asyncio.sleep(0)
                    task.cancel("repeated_cleanup_cancel")
                    await asyncio.sleep(0)
                    assert not task.done()
                    os.fstat(guards[0].lifecycle_descriptors[0])
                finally:
                    cleanup_released.set()
            if host == "calibration_create" and recovered_count != 1:
                with pytest.raises(BaseExceptionGroup) as failed_cleanup:
                    await task
                assert failed_cleanup.value.subgroup(asyncio.CancelledError) is not None
                errors = failed_cleanup.value.subgroup(KnowledgeContractError)
                assert errors is not None
                assert str(errors.exceptions[0]) == "calibration_container_reconciliation_failed"
                assert directory.is_dir()
            elif fails:
                with pytest.raises(BaseExceptionGroup) as captured:
                    await task
                assert captured.value.subgroup(asyncio.CancelledError) is not None
                assert failure in captured.value.exceptions
            else:
                with pytest.raises(asyncio.CancelledError, match="^first_cancel$"):
                    await task
        expected = ["worker_finished", "cleanup"]
        if host == "calibration_create":
            expected = ["worker_finished", "container_reconciled"]
            if recovered_count == 1:
                expected.extend(("container_verified", "container_removed", "cleanup"))
        assert events == expected
        with pytest.raises(OSError) as closed:
            os.fstat(guards[0].lifecycle_descriptors[0])
        assert closed.value.errno == errno.EBADF

    asyncio.run(scenario())


@pytest.mark.parametrize(("operation", "failure_at"), (
    ("acquire", None), ("finish", None), ("close", None),
    ("acquire", "acquire"), ("finish", "finish"), ("close", "finish"), ("acquire", "finish"),
))
def test_postgres_lease_waits_for_owned_thread_after_repeated_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str, failure_at: str | None,
) -> None:
    """重复取消不能丢弃迟到租约，也不能让关闭与仍在执行的维护并行。"""
    descriptor = os.open(tmp_path / "postgres.lock", os.O_CREAT | os.O_RDWR, 0o600)
    lease = postgres_lifecycle.EvaluationPostgresLease({}, "sha256:" + "b" * 64, descriptor, "a" * 64)
    released = Event()
    finishes: list[str] = []
    failure = RuntimeError("postgres operation failed")

    async def scenario() -> None:
        started = asyncio.Event()
        loop = asyncio.get_running_loop()

        def wait_for_release() -> None:
            loop.call_soon_threadsafe(started.set)
            assert released.wait(5), "test did not release the owned thread"

        def acquire(*_args: object) -> postgres_lifecycle.EvaluationPostgresLease:
            wait_for_release()
            if failure_at == "acquire":
                raise failure
            return lease

        def invoke(_value: object, _digest: object, action: str, **_kwargs: object) -> None:
            if operation != "acquire":
                wait_for_release()
            finishes.append(action)
            if failure_at == "finish":
                raise failure

        monkeypatch.setattr(postgres_lifecycle, "acquire_evaluation_postgres_lease", acquire)
        monkeypatch.setattr(postgres_lifecycle, "_invoke", invoke)
        task = asyncio.create_task(
            postgres_lifecycle.acquire_evaluation_postgres_lease_async(PRODUCTION_DEPLOYMENT_PATHS_V1, "a" * 64)
            if operation == "acquire" else postgres_lifecycle.finish_evaluation_postgres_lease(lease)
            if operation == "finish" else postgres_lifecycle.close_evaluation_postgres_lease(lease)
        )
        try:
            await started.wait()
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            released.set()
            if failure_at is not None:
                with pytest.raises(BaseExceptionGroup) as captured:
                    await task
                assert captured.value.subgroup(asyncio.CancelledError) is not None
                assert failure in captured.value.exceptions
            else:
                with pytest.raises(asyncio.CancelledError):
                    await task
        assert finishes == ([] if failure_at == "acquire" else ["finish"])
        assert lease.finished is (failure_at is None)
        if operation == "close" or (operation == "acquire" and failure_at != "acquire"):
            assert lease.descriptor == -1
            with pytest.raises(OSError) as closed:
                os.fstat(descriptor)
            assert closed.value.errno == errno.EBADF

    try:
        asyncio.run(scenario())
    finally:
        if lease.descriptor >= 0:
            os.close(lease.descriptor)


@pytest.mark.parametrize("cancel_phase", [None, "creation", "cleanup"])
def test_evaluation_control_uses_the_bound_instance_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_phase: str | None,
) -> None:
    """受管实例入口的创建与回收均持有到终态，重复取消不替换原取消或遗弃进程。"""
    target = tmp_path / "instance" / "evaluation-control"
    seen: list[Path] = []
    # 故障注入替身：将受管路径映射到临时目录，验证预检与执行采用同一入口。
    paths = cast(DeploymentPathsV1, SimpleNamespace(
        require_unchanged=lambda: None,
        host_path=lambda logical: target if logical == Path(KNOWLEDGE_EVALUATION_CONTROL_HELPER_PATH) else logical,
    ))
    def read(path: Path, **_kwargs: object) -> bytes:
        """记录已核验目标，不读取真实宿主文件。"""
        seen.append(path)
        return b"validated"

    monkeypatch.setattr(host_control, "os", SimpleNamespace(name="posix", geteuid=lambda: 0))
    monkeypatch.setattr(host_control, "read_trusted_root_regular_v1", read)
    async def run() -> None:
        creating, body, reaping = asyncio.Event(), asyncio.Event(), asyncio.Event()
        created, reaped = asyncio.Event(), asyncio.Event()
        closed: list[bool] = []
        # 故障注入替身：门控真实边界等待，不启动安装的宿主 helper。
        process = SimpleNamespace(
            stdin=SimpleNamespace(close=lambda: closed.append(True)),
            stdout=SimpleNamespace(read=AsyncMock(return_value=b"")), returncode=None,
        )

        async def wait() -> int:
            reaping.set()
            if cancel_phase is not None:
                await reaped.wait()
            process.returncode = 0
            return 0

        async def create(*_args: object, **_kwargs: object) -> SimpleNamespace:
            creating.set()
            if cancel_phase == "creation":
                await created.wait()
            return process

        process.wait = wait
        execute = AsyncMock(side_effect=create)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", execute)

        async def use() -> None:
            async with host_control.open_evaluation_host_control_v1(paths):
                body.set()
                if cancel_phase == "cleanup":
                    await asyncio.Event().wait()

        task = asyncio.create_task(use())
        try:
            if cancel_phase is None:
                await task
            else:
                await (creating if cancel_phase == "creation" else body).wait()
                task.cancel("first_cancel")
                if cancel_phase == "creation":
                    await asyncio.sleep(0)
                    task.cancel("second_cancel")
                    await asyncio.sleep(0)
                    assert not task.done()
                    created.set()
                await reaping.wait()
                task.cancel("cleanup_cancel")
                await asyncio.sleep(0)
                task.cancel("repeated_cleanup_cancel")
                await asyncio.sleep(0)
                assert not task.done()
                reaped.set()
                with pytest.raises(asyncio.CancelledError) as captured:
                    await task
                assert captured.value.args == ("first_cancel",)
        finally:
            created.set()
            reaped.set()
        assert closed == [True] and process.returncode == 0
        assert execute.await_args is not None and execute.await_args.args == (str(target),)

    asyncio.run(run())
    assert seen == [target]


@pytest.mark.parametrize("purpose", tuple(EvaluationExecutionPurposeV1))
def test_execution_descriptor_binds_model_only_for_version_evaluation(purpose: EvaluationExecutionPurposeV1) -> None:
    """版本评测冻结实际生成模型；校准输入不携带该绑定，序列化边界保持相同约束。"""
    definition = _stored_definition({})
    binding = _model_binding() if purpose is EvaluationExecutionPurposeV1.VERSION_EVALUATION else None
    descriptor = EvaluationRunDescriptorV1(_ref(700), _target(), definition.dataset_ref,
        definition.identity_digest, EvaluationAuthoritySourceV1.WORKBENCH, purpose, model_binding=binding)
    assert EvaluationRunDescriptorV1.from_object(descriptor.to_object()) == descriptor
    invalid_binding = _model_binding() if binding is None else None
    with pytest.raises(KnowledgeContractError, match="evaluation_input_model_binding_invalid"):
        replace(descriptor, model_binding=invalid_binding)
    invalid = descriptor.to_object()
    invalid["model_binding"] = None if invalid_binding is None else invalid_binding.to_canonical_object()
    with pytest.raises(KnowledgeContractError, match="evaluation_input_model_binding_invalid"):
        EvaluationRunDescriptorV1.from_object(invalid)


@pytest.mark.parametrize("changed", (None, "knowledge_version_ref", "built_access_revision",
                                     "evaluation_dataset_ref", "evaluation_definition_digest"))
def test_host_preparation_uses_database_space_and_verifies_frozen_payload(
    monkeypatch: pytest.MonkeyPatch, changed: str | None,
) -> None:
    """原任务载荷不复制空间字段；合法数据库目标可启动，版本、修订和定义错配仍拒绝。"""
    definition, target = _stored_definition({}), _target()
    descriptor = EvaluationRunDescriptorV1(_ref(700), target, definition.dataset_ref, definition.identity_digest,
                                          EvaluationAuthoritySourceV1.WORKBENCH,
        model_binding=_model_binding())
    payload: dict[str, object] = {
        "model_binding": _model_binding().to_canonical_object(),
        "knowledge_version_ref": target.knowledge_version_ref, "built_access_revision": target.built_access_revision,
        "evaluation_dataset_ref": definition.dataset_ref, "evaluation_definition_digest": definition.identity_digest,
        "attempt_ref": _ref(701), "retrieval_manifest_ref": _ref(702),
        "evaluation_access_revision": 1, "knowledge_version_state_revision": 2,
    }
    if changed is not None:
        payload[changed] = 2 if changed == "built_access_revision" else (
            "sha256:" + "f" * 64 if changed == "evaluation_definition_digest" else _ref(999))
    task = OneShotTaskInputV1(outbox_ref=descriptor.run_ref, operation_ref=_ref(703), attempt_count=1,
        task_code="kb-release-evaluation-once", candidate_lock_digest=target.implementation_lock_digest,
        version_manifest_digest="sha256:" + "b" * 64, database_claimed_at=_NOW, host_boot_id=_ref(704),
        preclaim_boottime_ns=1, profile_deadline_boottime_ns=10, task_input=payload)

    async def handle(_self: host_control.EvaluationHostControlV1, request: dict[str, object]) -> dict[str, object]:
        assert request["task_input"] == json.loads(task.canonical_bytes)
        return {"descriptor": descriptor.to_object(), "deployment_identity": None,
                "dataset_identity_digest": "sha256:" + "a" * 64, "policy_digest": "sha256:" + "b" * 64}

    monkeypatch.setattr(host_control.EvaluationHostControlV1, "handle", handle)
    # 故障注入替身：仅提供进程管道端点；任务解析和准备应答核验保持真实实现。
    process = cast(asyncio.subprocess.Process, SimpleNamespace(stdin=object(), stdout=object()))
    control = host_control.EvaluationHostControlV1(process)
    prepared = control.prepare(task, paths=PRODUCTION_DEPLOYMENT_PATHS_V1,
                               implementation_artifact_digest=target.implementation_artifact_digest)
    if changed is None:
        assert asyncio.run(prepared) == descriptor
    else:
        with pytest.raises(KnowledgeContractError, match="evaluation_control_input_changed"):
            asyncio.run(prepared)


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="需要 Linux 目录 FD 与 procfs")
@pytest.mark.parametrize("directory", ("short", "segment-" * 20, "知识库评测隔离目录" * 12),
                         ids=("short", "long-ascii", "long-unicode"))
def test_control_socket_address_keeps_original_directory_until_closed(
    tmp_path: Path, directory: str,
) -> None:
    """短地址绑定真实父目录；目录改名后仍定位原目录，退出时关闭目录 FD。"""
    # 各路径分量均低于文件系统限额，长的是完整目录路径而非 socket 文件名。
    parent = tmp_path
    for part in (directory[:60], directory[60:120], directory[120:]):
        if part:
            parent /= part
    parent.mkdir(parents=True)
    path = parent / "control.sock"
    if directory != "short":
        assert len(os.fsencode(path)) > 108

    working_directory = Path.cwd()
    with transport._posix_unix_address_v1(path) as (descriptor, address):
        assert Path.cwd() == working_directory
        assert len(os.fsencode(address)) < 108
        assert Path(address).name == path.name
        assert Path(address).parent.samefile(parent)
        moved = parent.with_name(parent.name + "-moved")
        parent.rename(moved)
        parent.mkdir()
        assert Path(address).parent.samefile(moved)
        assert not Path(address).parent.samefile(parent)
        assert os.path.samestat(os.fstat(descriptor), moved.stat())
    assert Path.cwd() == working_directory
    with pytest.raises(OSError) as closed:
        os.fstat(descriptor)
    assert closed.value.errno == errno.EBADF


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="需要 Linux 目录 FD 与 procfs")
@pytest.mark.parametrize("failure", (OSError(errno.ECONNREFUSED, "refused"), asyncio.CancelledError()))
def test_unix_connection_releases_parent_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: BaseException,
) -> None:
    """连接失败或取消后关闭目录 FD，并逐字传播原异常。"""
    opened: list[int] = []
    real_open = os.open

    def record_open(path: Path, flags: int) -> int:
        """仅记录生产函数实际取得的目录 FD，不代替系统打开动作。"""
        descriptor = real_open(path, flags)
        opened.append(descriptor)
        return descriptor

    async def fail_connection(path: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """确认连接期间地址仍指向原目录，再模拟底层失败。"""
        assert Path(path).parent.samefile(tmp_path)
        raise failure

    monkeypatch.setattr(os, "open", record_open)
    monkeypatch.setattr(asyncio, "open_unix_connection", fail_connection)
    with pytest.raises(type(failure)) as raised:
        asyncio.run(transport.open_posix_unix_connection_v1(tmp_path / "control.sock"))
    assert raised.value is failure
    assert len(opened) == 1
    with pytest.raises(OSError) as closed:
        os.fstat(opened[0])
    assert closed.value.errno == errno.EBADF


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="需要 Linux 目录 FD 与 procfs")
@pytest.mark.parametrize("replacement", ("unchanged", "removed", "replaced"))
@pytest.mark.parametrize("failure", (RuntimeError("startup failed"), asyncio.CancelledError()))
def test_unix_server_cleanup_preserves_startup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replacement: str, failure: BaseException,
) -> None:
    """启动失败仅清理本次 socket；名称消失不遮蔽取消，替换文件不被误删。"""
    path = tmp_path / "control.sock"

    class BoundListener:
        """以真实文件 FD 持有绑定 inode，监听启动由当前用例注入失败。"""

        def __init__(self, family: int, kind: int) -> None:
            assert (family, kind) == (socket.AF_UNIX, socket.SOCK_STREAM)
            self.descriptor = -1
            self.bound_descriptor = -1
            self.parent_descriptor = -1

        def setblocking(self, blocking: bool) -> None:
            assert not blocking

        def bind(self, address: str) -> None:
            assert Path(address).parent.samefile(tmp_path)
            self.parent_descriptor = int(Path(address).parent.name)
            self.descriptor = os.open(address, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            self.bound_descriptor = self.descriptor

        def close(self) -> None:
            if self.descriptor >= 0:
                os.close(self.descriptor)
                self.descriptor = -1

    listeners: list[BoundListener] = []

    async def connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """此场景在监听启动前失败，不会接收业务连接。"""
        writer.close()
        await writer.wait_closed()

    async def fail_start(
        callback: Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]],
        *, sock: BoundListener,
    ) -> asyncio.AbstractServer:
        """在绑定完成后的 await 阶段改变目录项，并传播原启动失败。"""
        listeners.append(sock)
        assert callback is connected
        if replacement != "unchanged":
            path.unlink()
        if replacement == "replaced":
            path.write_text("replacement", encoding="utf-8")
        raise failure

    monkeypatch.setattr(transport, "socket", SimpleNamespace(
        socket=BoundListener, AF_UNIX=socket.AF_UNIX, SOCK_STREAM=socket.SOCK_STREAM,
    ))
    monkeypatch.setattr(asyncio, "start_unix_server", fail_start)
    with pytest.raises(type(failure)) as raised:
        asyncio.run(transport.start_posix_unix_server_v1(connected, path=path))
    assert raised.value is failure
    assert len(listeners) == 1 and listeners[0].descriptor == -1
    for descriptor in (listeners[0].bound_descriptor, listeners[0].parent_descriptor):
        with pytest.raises(OSError) as closed:
            os.fstat(descriptor)
        assert closed.value.errno == errno.EBADF
    if replacement == "replaced":
        assert path.read_text(encoding="utf-8") == "replacement"
    else:
        assert not path.exists()


def test_failed_container_diagnostics_exclude_output_and_exception_messages(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """坏行不掩盖此前合法位置；正文、重复字段和结构超限均不能成为诊断。"""
    position = {"exception_type": "ValueError", "module": "execution_identity.py",
                "function": "_require_current", "line": 320}
    location = {"diagnostic": "runtime_failure_location", "causes": [position]}
    duplicate = json.dumps({**location, "causes": [{**position, "line": 999}]}).replace(
        '{"diagnostic":', '{"diagnostic":"unregistered","diagnostic":', 1,
    )

    def output(container: str, *, maximum_stream_bytes: int) -> tuple[str, str]:
        assert container == "a" * 64 and maximum_stream_bytes == 65_536
        return "synthetic private stdout", "\n".join((
            json.dumps(location), "synthetic private exception",
            json.dumps({**location, "message": "synthetic private body"}),
            duplicate, "[" * 20_000 + "]" * 20_000,
        ))

    # 故障注入替身：只替换有界 Docker 日志读取，正式位置记录校验和转发均保持原实现。
    executor = cast(PosixBoundedDockerExecutorV1, SimpleNamespace(read_output=output))
    host_execution.write_evaluation_failure_location_v1(executor, "a" * 64)
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err and json.loads(captured.err) == location
    assert "synthetic private" not in captured.err


def test_prepared_run_executes_once_and_deadline_only_allows_failure_finish() -> None:
    """启动前持久登记覆盖崩溃；期限到达后不能继续读取、开始执行或提交成功。"""
    async def scenario() -> None:
        active = True

        def require_active() -> None:
            if not active:
                raise KnowledgeContractError("evaluation_original_execution_expired")

        runs = AsyncMock()
        runs.begin.return_value = True
        definition, target, policy = _stored_definition({}), _target(), _policy()
        endpoint = EvaluationControlEndpointV1(
            run_ref=_ref(700), definition=definition, target=target, policy_canonical_bytes=policy,
            authority_source="workbench", runs=runs, organization_context_ref="test",
            caller_deadline=KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=1), 20),
            current_operator=AsyncMock(), current_access=AsyncMock(), require_active=require_active,
        )
        await endpoint.prepare_run()
        assert runs.begin.await_count == 1
        request = {"action": "begin", "definition_digest": definition.identity_digest,
                   "target_digest": target.evaluation_target_identity_digest,
                   "policy_digest": json.loads(policy)["evaluation_policy_digest"], "authority_source": "workbench"}
        assert request["policy_digest"] != "sha256:" + sha256(policy).hexdigest()
        assert await endpoint.handle(request) == {"created": True}
        assert await endpoint.handle(request) == {"created": False}
        with pytest.raises(KnowledgeContractError, match="requires_reconciliation"):
            await endpoint.prepare_run()
        assert runs.begin.await_count == 1
        active = False
        for action in (request, {"action": "context"}, {"action": "finish", "failure_code": None, "resources": None}):
            with pytest.raises(KnowledgeContractError, match="execution_expired"):
                await endpoint.handle(action)
        measured = EvaluationRunResourceObservationV1(10, 21, None, None, None, None)
        assert await endpoint.handle({"action": "finish", "failure_code": "evaluation_execution_failed",
                                      "resources": measured.to_object()}) == {"saved": True}
        assert runs.finish.await_args.kwargs["resources"] == measured
        assert runs.begin.await_count == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("cancellations", (1, 2))
@pytest.mark.parametrize("fails", (False, True))
def test_canceled_consumer_drains_its_response_before_host_status(
    monkeypatch: pytest.MonkeyPatch, cancellations: int, fails: bool,
) -> None:
    """消费者取消后不重发原写入；宿主随后读状态不能误收上一动作应答。"""
    async def scenario() -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        sent: list[str] = []
        closed: list[bool] = []
        failure = RuntimeError("control exchange failed")

        async def write(_writer: object, value: dict[str, object]) -> None:
            sent.append(str(value["action"]))

        async def read(_reader: object) -> dict[str, object]:
            if len(sent) == 1:
                entered.set()
                await release.wait()
                if fails:
                    raise failure
                return {"result": {"saved": True}}
            return {"result": {"actual_status": "finished"}}

        monkeypatch.setattr(host_control, "_write_frame", write)
        monkeypatch.setattr(host_control, "_read_frame", read)
        # 故障注入替身：最小进程对象只暴露控制通道消费的 stdin/stdout，用于验证取消回收。
        process = cast(asyncio.subprocess.Process, SimpleNamespace(
            stdin=SimpleNamespace(close=lambda: closed.append(True)), stdout=object(),
        ))
        control = host_control.EvaluationHostControlV1(process)
        consumer = asyncio.create_task(control.handle({"action": "finish"}))
        await entered.wait()
        for _ in range(cancellations):
            consumer.cancel()
            await asyncio.sleep(0)
        release.set()
        if fails:
            with pytest.raises(BaseExceptionGroup) as captured:
                await consumer
            assert captured.value.subgroup(asyncio.CancelledError) is not None
            assert failure in captured.value.exceptions
            with pytest.raises(KnowledgeContractError, match="evaluation_control_connection_closed"):
                await control.handle({"action": "status"})
            assert sent == ["finish"] and closed == [True]
        else:
            with pytest.raises(asyncio.CancelledError):
                await consumer
            assert await control.handle({"action": "status"}) == {"actual_status": "finished"}
            assert sent == ["finish", "status"] and not closed

    asyncio.run(scenario())


def _receipt() -> EvaluationExecutionReceiptV1:
    """日期为已发生的测试时间；资源未知保持为空，不给未执行场景填造成功观察。"""
    return EvaluationExecutionReceiptV1(
        run_ref=_ref(700), target_identity_digest="sha256:" + "a" * 64,
        definition_digest="sha256:" + "b" * 64, dataset_identity_digest="sha256:" + "c" * 64,
        policy_digest="sha256:" + "d" * 64, result_kind="completed", producer_exit_code=0,
        cleanup_status="clean", environment_profile="isolated_test", started_at=_NOW,
        finished_at=_NOW + timedelta(seconds=2), resources=None, failure_code=None, failure_stage=None,
    )


def _metadata(receipt: EvaluationExecutionReceiptV1) -> dict[str, object]:
    """模拟独立数据库元数据，其结束时刻不由结果文件控制。"""
    return {"run_ref": receipt.run_ref, "target_identity_digest": receipt.target_identity_digest,
            "definition_digest": receipt.definition_digest, "policy_digest": receipt.policy_digest,
            "execution_finished_at": (_NOW + timedelta(seconds=1)).isoformat(),
            "failure_code": None, "resources": None}


@pytest.mark.parametrize("case", (
    "completed", "unfinished", "run_mismatch", "task_mismatch", "unstarted", "process_failed", "oom", "canceled",
))
def test_lost_receipt_uses_original_finished_facts_and_actual_exit(case: str) -> None:
    """丢失回执不产生第二次执行；真实失败和取消保持原语义，身份与未结束事实拒绝恢复。"""
    definition, target = _stored_definition({}), _target()
    descriptor = EvaluationRunDescriptorV1(_ref(700), target, definition.dataset_ref, definition.identity_digest,
                                          EvaluationAuthoritySourceV1.WORKBENCH,
        model_binding=_model_binding())
    payload = {"model_binding": _model_binding().to_canonical_object(),
        "knowledge_version_ref": target.knowledge_version_ref,
        "built_access_revision": target.built_access_revision, "evaluation_dataset_ref": definition.dataset_ref,
        "evaluation_definition_digest": definition.identity_digest}
    # 故障注入替身：仅提供回执形成读取的冻结任务字段，真实退出与结束记录仍由正式函数核验。
    task = cast(OneShotTaskInputV1, SimpleNamespace(outbox_ref=descriptor.run_ref,
        candidate_lock_digest=target.implementation_lock_digest, task_input_object=lambda: payload))
    actual = EvaluationContainerObservationV1(_NOW, _NOW + timedelta(seconds=2),
        137 if case == "canceled" else 1 if case == "process_failed" else 0, case == "oom")
    metadata = {"run_ref": descriptor.run_ref,
        "target_identity_digest": target.evaluation_target_identity_digest,
        "definition_digest": definition.identity_digest,
        "policy_digest": json.loads(_policy())["evaluation_policy_digest"],
        "execution_finished_at": (_NOW + timedelta(seconds=1)).isoformat(),
        "failure_code": "evaluation_canceled" if case == "canceled" else None, "resources": None}
    if case == "unfinished":
        metadata["execution_finished_at"] = None
    elif case == "run_mismatch":
        metadata["run_ref"] = _ref(999)
    elif case == "task_mismatch":
        payload["knowledge_version_ref"] = _ref(999)
    elif case == "unstarted":
        actual = EvaluationContainerObservationV1(None, None, None, False, _NOW)
    result = {"descriptor": descriptor.to_object(), "metadata": metadata,
        "dataset_identity_digest": json.loads(definition.manifest_canonical_bytes)["dataset_identity_digest"]}
    if case in {"unfinished", "run_mismatch", "task_mismatch", "unstarted"}:
        with pytest.raises(KnowledgeContractError):
            host_execution.form_exited_evaluation_receipt_v1(result, actual, task=task,
                artifact_digest=target.implementation_artifact_digest, environment_profile="isolated_test")
    else:
        receipt = host_execution.form_exited_evaluation_receipt_v1(result, actual, task=task,
            artifact_digest=target.implementation_artifact_digest, environment_profile="isolated_test")
        assert receipt.run_ref == descriptor.run_ref and receipt.resources is None
        assert receipt.result_kind == ("canceled" if case == "canceled" else
                                       "failed_infrastructure" if case in {"process_failed", "oom"} else "completed")
        assert (receipt.started_at, receipt.finished_at, receipt.producer_exit_code) == (
            actual.started_at, actual.finished_at, actual.exit_code)


def test_completed_receipt_requires_matching_docker_and_database_facts() -> None:
    """退出码、OOM、待结束记录、失败和错误目标均不能因结果文件写有完成而通过。"""
    receipt = _receipt()
    actual = EvaluationContainerObservationV1(receipt.started_at, receipt.finished_at, 0, False)
    metadata = _metadata(receipt)
    require_evaluation_run_exit_v1(metadata, receipt, actual)
    for changed, container in (
        (metadata, replace(actual, exit_code=1)), (metadata, replace(actual, out_of_memory=True)),
        ({**metadata, "failure_code": "evaluation_execution_failed"}, actual),
        ({**metadata, "execution_finished_at": None}, actual),
        ({**metadata, "target_identity_digest": "sha256:" + "e" * 64}, actual),
    ):
        with pytest.raises(KnowledgeContractError):
            require_evaluation_run_exit_v1(changed, receipt, container)


def test_unstarted_receipt_requires_empty_preparation_failure_and_actual_created_container() -> None:
    """准备失败记录空起止与退出码；Docker 默认 0、进程启动和其他失败均不能冒充未执行。"""
    receipt = replace(_receipt(), started_at=None, producer_exit_code=None, result_kind="failed_infrastructure",
                      failure_stage="input_load", failure_code="environment_mismatch")
    assert EvaluationExecutionReceiptV1.from_canonical_bytes(receipt.canonical_bytes()) == receipt
    metadata = {**_metadata(receipt), "failure_code": "evaluation_preparation_failed",
                "execution_finished_at": receipt.finished_at.isoformat()}
    actual = EvaluationContainerObservationV1(None, None, None, False, _NOW)
    require_evaluation_run_exit_v1(metadata, receipt, actual)
    for changed, container in (
        (metadata, replace(actual, exit_code=0)), (metadata, replace(actual, started_at=_NOW)),
        (metadata, replace(actual, created_at=None)),
        ({**metadata, "failure_code": "evaluation_execution_failed"}, actual),
        ({**metadata, "execution_finished_at": (_NOW + timedelta(seconds=1)).isoformat()}, actual),
    ):
        with pytest.raises(KnowledgeContractError):
            require_evaluation_run_exit_v1(changed, receipt, container)
    for change in ({"producer_exit_code": 0}, {"failure_stage": "execution"}, {"failure_code": "resource_exhausted"}):
        with pytest.raises(KnowledgeContractError):
            EvaluationExecutionReceiptV1.from_canonical_bytes(
                canonical_json_bytes_v1({**json.loads(receipt.canonical_bytes()), **change}))


def test_crash_can_be_recorded_after_exit_but_cannot_be_relabelled_success() -> None:
    """宿主在容器崩溃后结束原运行，保留缺失资源；不要求崩溃进程提前写出失败记录。"""
    receipt = replace(_receipt(), result_kind="failed_infrastructure", producer_exit_code=137,
                      failure_stage="execution", failure_code="resource_exhausted")
    actual = EvaluationContainerObservationV1(receipt.started_at, receipt.finished_at, 137, True)
    metadata = {**_metadata(receipt), "failure_code": "evaluation_execution_failed",
                "execution_finished_at": (receipt.finished_at + timedelta(seconds=1)).isoformat()}
    require_evaluation_run_exit_v1(metadata, receipt, actual)
    with pytest.raises(KnowledgeContractError):
        require_evaluation_run_exit_v1(metadata, replace(receipt, result_kind="canceled",
            failure_stage="operator_cancel", failure_code="operator_canceled"), actual)


@pytest.mark.parametrize(("wait_for_input", "postgres_fails", "close_only_fails"), (
    (False, False, False), pytest.param(True, False, False,
        marks=pytest.mark.skipif(os.name != "posix", reason="Linux lifecycle pipe readiness")),
    (False, True, False), (False, False, True),
))
def test_supervisor_stops_original_container_and_closes_failed_run_before_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wait_for_input: bool, postgres_fails: bool, close_only_fails: bool,
) -> None:
    """退出事实先于回执；最终租约失败只合并本次执行的实际主异常，不引入外层已处理异常。"""
    definition, target = _stored_definition({}), _target()
    descriptor = EvaluationRunDescriptorV1(_ref(700), target, definition.dataset_ref, definition.identity_digest,
                                            EvaluationAuthoritySourceV1.WORKBENCH,
        model_binding=_model_binding())
    events: list[str] = []
    policy_digest = json.loads(_policy())["evaluation_policy_digest"]
    metadata: dict[str, object] = {
        "run_ref": descriptor.run_ref, "target_identity_digest": target.evaluation_target_identity_digest,
        "definition_digest": definition.identity_digest, "policy_digest": policy_digest,
        "execution_finished_at": None, "failure_code": None, "resources": None,
    }
    process = SimpleNamespace(returncode=None if wait_for_input else 1, stdin=object())

    class Prepared:
        def __init__(self, guard: DockerExecutionGuardV1) -> None:
            self.guard, self.polls = guard, 0

        def require_control_peer(self, _pid: int) -> None:
            pass

        def execution_installation(self) -> dict[str, object]:
            self.polls += 1
            if self.polls == 1:
                raise execution_host.EvaluationProducerNotReadyV1("producer starting")
            descriptor = self.guard.lifecycle_descriptors[0]
            os.set_blocking(descriptor, False)
            with pytest.raises(BlockingIOError):
                os.read(descriptor, 1)
            events.append("lifecycle_retained")
            process.returncode = 1
            raise RuntimeError("synthetic producer exit after readiness wait")

    async def handle(request: dict[str, object]) -> dict[str, object]:
        if request["action"] == "finish":
            assert request["failure_code"] == "evaluation_execution_failed" and request["resources"] is None
            events.append("failure_saved")
            metadata.update(failure_code=request["failure_code"],
                            execution_finished_at=(_NOW + timedelta(seconds=3)).isoformat())
            return {"saved": True}
        return dict(metadata)

    @asynccontextmanager
    async def control(*_args: object) -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace(prepare=AsyncMock(return_value=descriptor), handle=handle,
                              dataset_identity_digest="sha256:" + "c" * 64, policy_digest=policy_digest)
        events.append("control_closed")

    @asynccontextmanager
    async def socket(*_args: object, **_kwargs: object) -> AsyncIterator[None]:
        try:
            yield
        finally:
            events.append("socket_closed")

    monkeypatch.setattr(execution_host, "PreparedEvaluationContainerIdentityV1", Prepared)
    monkeypatch.setattr(host_execution, "prepare_evaluation_container_identity_v1",
                        lambda **kwargs: Prepared(kwargs["guard"]))
    monkeypatch.setattr(host_execution, "open_evaluation_host_control_v1", control)
    monkeypatch.setattr(host_execution, "serve_evaluation_control_v1", socket)
    monkeypatch.setattr(
        host_execution,
        "start_evaluation_docker_attach_v1",
        AsyncMock(return_value=process),
    )
    monkeypatch.setattr(host_execution, "stop_evaluation_container_v1",
                        lambda *_args: events.append("container_stopped"))
    monkeypatch.setattr(host_execution, "read_evaluation_container_observation_v1", lambda *_args:
        EvaluationContainerObservationV1(_NOW, _NOW + timedelta(seconds=2), 1, False))
    monkeypatch.setattr(host_execution, "write_evaluation_failure_location_v1", lambda *_args: None)
    monkeypatch.setattr(os, "pipe2", lambda _flags: os.pipe(), raising=False)
    monkeypatch.setattr(os, "O_CLOEXEC", 0, raising=False)
    monkeypatch.setattr(time, "CLOCK_BOOTTIME", 7, raising=False)
    monkeypatch.setattr(time, "clock_gettime_ns", lambda _clock: 1, raising=False)
    directory = tmp_path / "control"
    directory.mkdir()
    receipts: list[EvaluationExecutionReceiptV1] = []

    lease_fd = os.open(tmp_path / "postgres.lock", os.O_CREAT | os.O_RDWR, 0o600)
    lease = postgres_lifecycle.EvaluationPostgresLease({}, "sha256:" + "b" * 64, lease_fd, "a" * 64)
    acquire_lease = AsyncMock(return_value=lease)
    monkeypatch.setattr(host_execution, "acquire_evaluation_postgres_lease_async", acquire_lease)
    owners: list[asyncio.Task[None]] = []
    finish_failure, close_failure = RuntimeError("first finish failed"), ValueError("close finish failed")

    def finish_postgres(
        value: dict[str, object], digest: str, action: str, *,
        descriptor: int | None = None, container_id: str | None = None,
    ) -> None:
        """只隔离真实 PG 维护程序；租约的发布前清理和最终句柄释放仍执行原实现。"""
        assert value == lease.value and digest == lease.digest and action == "finish"
        assert descriptor == lease_fd and container_id == lease.container_id
        events.append("postgres_finished")
        if postgres_fails:
            if events.count("postgres_finished") == 1:
                owners[0].get_loop().call_soon_threadsafe(owners[0].cancel)
                raise finish_failure
            raise close_failure

    monkeypatch.setattr(postgres_lifecycle, "_invoke", finish_postgres)
    if close_only_fails:
        async def fail_after_close(actual: postgres_lifecycle.EvaluationPostgresLease) -> None:
            """完成真实租约关闭后报告故障，核对调用者异常不会被加入本次结果。"""
            await postgres_lifecycle.close_evaluation_postgres_lease(actual)
            raise close_failure

        monkeypatch.setattr(host_execution, "close_evaluation_postgres_lease", fail_after_close)

    def publish(receipt: EvaluationExecutionReceiptV1) -> None:
        events.append("receipt_published")
        receipts.append(receipt)

    execution = host_execution.PosixEvaluationExecutionV1(
        # 故障注入替身：只替代任务交付；原载荷、制品和截止时间均通过正式核验。
        task=cast(OneShotTaskInputV1, SimpleNamespace(outbox_ref=descriptor.run_ref,
            profile_deadline_boottime_ns=10**12, candidate_lock_digest=target.implementation_lock_digest,
            task_input_object=lambda: {"model_binding": _model_binding().to_canonical_object(),
        "knowledge_version_ref": target.knowledge_version_ref,
                "built_access_revision": target.built_access_revision, "evaluation_dataset_ref": definition.dataset_ref,
                "evaluation_definition_digest": definition.identity_digest})),
        # 故障注入替身：路径只提供退出回执需要的 approved_root；PG 租约由上面的受控边界交付。
        paths=cast(DeploymentPathsV1, SimpleNamespace(approved_root=tmp_path)),
        # 故障注入替身：该失败清理分支不调用 Docker executor，仅要求对象占位保持构造合同。
        executor=cast(PosixBoundedDockerExecutorV1, object()),
        # 故障注入替身：该失败清理分支不读取容器 spec，使用不可调用占位验证无意外访问。
        spec=cast(DockerContainerSpecV1, object()),
        container_id="a" * 64,
        control_directory=directory, implementation_artifact_digest=target.implementation_artifact_digest,
        cleanup_secrets=lambda: events.append("secrets_removed"), publish=publish,
    )
    async def run() -> None:
        owner = asyncio.current_task()
        assert owner is not None
        owners.append(owner)
        try:
            raise LookupError("handled-caller-failure")
        except LookupError:
            await execution._run()

    try:
        if postgres_fails:
            with pytest.raises(BaseExceptionGroup) as captured:
                asyncio.run(run())
            first, final = captured.value.exceptions
            assert isinstance(first, BaseExceptionGroup) and final is close_failure
            assert first.subgroup(asyncio.CancelledError) is not None and finish_failure in first.exceptions
            causes = cast(list[dict[str, object]], failure_location_record_v1(captured.value)["causes"])
            types = {item["exception_type"] for item in causes}
            assert {"CancelledError", "RuntimeError", "ValueError"} <= types
        elif close_only_fails:
            with pytest.raises(ValueError) as closed_error:
                asyncio.run(run())
            assert closed_error.value is close_failure
        else:
            asyncio.run(run())
    finally:
        if lease.descriptor >= 0:
            os.close(lease.descriptor)
    acquire_lease.assert_awaited_once_with(execution.paths, execution.container_id)
    assert lease.finished is (not postgres_fails) and lease.descriptor == -1
    with pytest.raises(OSError) as closed:
        os.fstat(lease_fd)
    assert closed.value.errno == errno.EBADF
    assert events == [*(["lifecycle_retained"] if wait_for_input else []),
                      "socket_closed", "container_stopped", "failure_saved", "control_closed",
                      "secrets_removed", "postgres_finished",
                      "postgres_finished" if postgres_fails else "receipt_published"]
    assert len(receipts) == (0 if postgres_fails else 1) and not directory.exists()
    if receipts:
        assert receipts[0].result_kind == "failed_infrastructure" and receipts[0].resources is None


@pytest.mark.parametrize("changed", [{}, {"Running": True}, {"Pid": 123}, {"StartedAt": "2026-01-01T00:00:00"}])
def test_container_readback_requires_stopped_full_id_and_aware_timestamps(changed: dict[str, object]) -> None:
    """Docker 客户端成功和未知时区都不能代表原容器的可信退出。"""
    state = {"Status": "exited", "Running": False, "Pid": 0, "Dead": False, "ExitCode": 0, "OOMKilled": False,
             "StartedAt": _NOW.isoformat(), "FinishedAt": (_NOW + timedelta(seconds=1)).isoformat(), **changed}
    calls: list[tuple[str, ...]] = []

    def run(arguments: tuple[str, ...], _seconds: int, _check: bool) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        return subprocess.CompletedProcess(arguments, 0, json.dumps([{"Id": "a" * 64, "State": state}]), "")

    # 故障注入替身：最小 Docker executor 固定 inspect/stop 返回，用于验证退出状态拒绝规则。
    executor = cast(PosixBoundedDockerExecutorV1, SimpleNamespace(docker_binary_v1=Path("/usr/bin/docker"), run=run))
    if changed:
        with pytest.raises(KnowledgeContractError):
            read_evaluation_container_observation_v1(executor, "a" * 64)
    else:
        assert read_evaluation_container_observation_v1(executor, "a" * 64).exit_code == 0
    stop_evaluation_container_v1(executor, "a" * 64)
    assert calls[-1][1:] == ("stop", "--timeout", "10", "a" * 64)
    before = len(calls)
    with pytest.raises(KnowledgeContractError):
        stop_evaluation_container_v1(executor, "friendly-name")
    assert len(calls) == before


@pytest.mark.parametrize("changed", ({}, {"StartedAt": _NOW.isoformat()}, {"ExitCode": 1}, {"Paused": True}))
def test_created_container_does_not_report_default_exit_code_as_execution(changed: dict[str, object]) -> None:
    """只有从未运行的精确原容器可记空执行；Docker 默认退出码 0 不能形成成功退出。"""
    state = {"Status": "created", "Running": False, "Pid": 0, "Dead": False, "ExitCode": 0, "OOMKilled": False,
             "StartedAt": "0001-01-01T00:00:00Z", "FinishedAt": "0001-01-01T00:00:00Z",
             "Paused": False, "Restarting": False, **changed}
    def run(arguments: tuple[str, ...], _seconds: int, _check: bool) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(arguments, 0, json.dumps([
            {"Id": "a" * 64, "State": state, "RestartCount": 0, "Created": _NOW.isoformat()}]), "")
    # 故障注入替身：只替代 Docker inspect 响应，未启动事实和默认退出码校验使用正式实现。
    executor = cast(PosixBoundedDockerExecutorV1, SimpleNamespace(docker_binary_v1=Path("/usr/bin/docker"), run=run))
    if changed:
        with pytest.raises(KnowledgeContractError):
            read_evaluation_container_observation_v1(executor, "a" * 64)
    else:
        assert read_evaluation_container_observation_v1(executor, "a" * 64) == (
            EvaluationContainerObservationV1(None, None, None, False, _NOW))
