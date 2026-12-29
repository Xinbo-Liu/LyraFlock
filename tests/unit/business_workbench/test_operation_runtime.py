"""工作台只消费知识控制接续计划，并维持账户能力与 helper 失败边界。"""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, create_autospec

import pytest

from agent_contracts.knowledge.analysis import AcceptedKnowledgeActorV1
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from business_workbench.control.knowledge import KnowledgeManagementCoordinator
from knowledge_base.domain.governance.control import (
    OperationCommandTypeV1,
    OperationFollowUpV1,
    OperationNextActionV1,
    OperationProgressPhaseV1,
    OperationProgressV1,
    OperationStateV1,
    OperationStatusDetailV1,
    OperationStatusV1,
)
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1, ManagementRoleV1
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1


def test_oci_import_reports_wait_only_before_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    """未连上执行端时显示可自动恢复的排队原因，交付后的超时仍按未知回执处理。"""
    import os

    import httpx2 as httpx

    from agent_contracts.deployment.runtime_layout import RUNTIME_UID
    from knowledge_base.domain.execution.storage_capacity import ImportWaitReason
    from knowledge_base.domain.governance.control import AdministrativeProcessingKindV1
    from knowledge_base.domain.governance.operation_continuation import OperationProcessingActionV1
    from lyraflock_server.oci import ports

    pending_errors = iter((httpx.ConnectError("unreachable"), httpx.ReadTimeout("response lost")))

    def exchange(_request: httpx.Request) -> httpx.Response:
        raise next(pending_errors)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **_: httpx.MockTransport(exchange))
    monkeypatch.setattr(os, "getuid", lambda: RUNTIME_UID, raising=False)
    assert ports.oci_workbench_ports(knowledge=False).operations is None
    runtime = ports.oci_workbench_ports(knowledge=True).operations
    assert runtime is not None
    action = OperationProcessingActionV1(AdministrativeProcessingKindV1.IMPORT, "0195b623-2a7e-7001-8000-000000000001")
    assert asyncio.run(runtime.wake((action,))) is ImportWaitReason.EXECUTOR_UNAVAILABLE
    with pytest.raises(OSError, match="workbench_operations_unavailable"):
        asyncio.run(runtime.wake((action,)))


@pytest.mark.parametrize(("phase", "drain_fails"), (("reading", False), ("reading", True), ("creation", False)))
def test_helper_reaps_before_propagating_first_of_repeated_cancellations(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, phase: str, drain_fails: bool,
) -> None:
    """取消请求先结束原调用进程；重复取消不能遗弃回收或替换首次取消。"""
    from lyraflock_server.native.operation_runtime import invoke_operation_helper

    async def scenario() -> None:
        opened, deliver = asyncio.Event(), asyncio.Event()
        reading, waiting, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        cancellations: list[asyncio.CancelledError] = []
        drain_failure = OSError("synthetic_pipe_read_failure")

        class Output:
            async def readexactly(self, _count: int) -> bytes:
                reading.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError as error:
                    cancellations.append(error)
                    raise
                raise AssertionError("blocked output unexpectedly completed")

            async def read(self, _count: int) -> bytes:
                if drain_fails:
                    raise drain_failure
                return b""

        class Process:
            stdout = Output()
            returncode: int | None = None
            killed = False

            def kill(self) -> None:
                self.killed = True

            async def wait(self) -> int:
                waiting.set()
                await release.wait()
                self.returncode = -9
                return -9

        process = Process()

        async def spawn(*_arguments: str, **_options: object) -> Process:
            opened.set()
            if phase == "creation":
                await deliver.wait()
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        caller = asyncio.create_task(invoke_operation_helper(("maintenance",), helper_path=tmp_path / "wake-operation"))
        try:
            await asyncio.wait_for((opened if phase == "creation" else reading).wait(), timeout=2)
            caller.cancel("first cancellation")
            if phase == "creation":
                await asyncio.sleep(0)
                caller.cancel("creation cancellation")
                deliver.set()
            await asyncio.wait_for(waiting.wait(), timeout=2)
            caller.cancel("second cancellation")
            advanced = asyncio.Event()
            asyncio.get_running_loop().call_soon(advanced.set)
            await advanced.wait()
            assert not caller.done() and process.killed and process.returncode is None
            release.set()
            with pytest.raises(asyncio.CancelledError) as caught:
                await caller
            assert caught.value.args == ("first cancellation",)
            if phase == "reading":
                assert caught.value is cancellations[0]
            assert caught.value.__cause__ is (drain_failure if drain_fails else None)
            assert process.returncode == -9
        finally:
            deliver.set()
            release.set()
            await asyncio.gather(caller, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("size", (4096, 4097, 65536))
def test_helper_bounds_real_output_and_reaps_overflow(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, size: int,
) -> None:
    """完整上限响应可用；超限且不退出的进程立即拒绝，排空管道后完成回收。"""
    from lyraflock_server.native.operation_runtime import invoke_operation_helper

    async def scenario() -> None:
        processes: list[asyncio.subprocess.Process] = []
        create_process = asyncio.create_subprocess_exec
        script = (
            "import os,threading;"
            f"data=b'x'*{size};"
            "[os.write(1,data[start:start+1024]) for start in range(0,len(data),1024)];"
            + ("threading.Event().wait()" if size > 4096 else "")
        )

        async def spawn(
            *_arguments: str, stdin: int, stdout: int, stderr: int, limit: int,
        ) -> asyncio.subprocess.Process:
            process = await create_process(
                sys.executable, "-IBS", "-c", script, stdin=stdin, stdout=stdout, stderr=stderr, limit=limit,
            )
            processes.append(process)
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        if size > 4096:
            with pytest.raises(OSError, match="^management_followup_unavailable$"):
                await invoke_operation_helper(("maintenance",), helper_path=tmp_path / "wake-operation")
        else:
            assert await invoke_operation_helper(
                ("maintenance",), helper_path=tmp_path / "wake-operation",
            ) == b"x" * size
        assert len(processes) == 1 and processes[0].returncode is not None

    asyncio.run(scenario())


def _manager(
    *, task_types: tuple[OutboxTaskTypeV1, ...] = (OutboxTaskTypeV1.DELETION,), build_required: bool = True,
    ready_imports: tuple[str, ...] = (),
) -> KnowledgeManagementCoordinator:
    """消费真实控制计划，仅替代当前可执行事实的数据库读端口。"""

    from knowledge_base.application.control.operations import KnowledgeControlService
    from knowledge_base.ports.control import ControlOperationRepositoryPort

    async def follow_up(reference: str) -> OperationFollowUpV1:
        return OperationFollowUpV1(reference, task_types, build_required)

    repository = create_autospec(ControlOperationRepositoryPort, instance=True)
    repository.read_operation_follow_up.side_effect = follow_up
    from lyraflock_server.native.operation_runtime import host_operation_dispatcher

    return KnowledgeManagementCoordinator(
        KnowledgeControlService(repository, use_policy=GENERAL_KNOWLEDGE_POLICY_V1),
        host_operation_dispatcher(helper_path=Path("/fixture/candidate/libexec/wake-operation").resolve()),
        next_imports=AsyncMock(return_value=ready_imports),
        caller_uid=10001,
    )


def test_capacity_receipt_expires_before_the_next_import_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """普通读取及人工接续共用宿主短期回执，资源恢复后立即允许原操作推进。"""
    from business_workbench.control import knowledge
    from business_workbench.management_contracts import OperationView
    from knowledge_base.domain.execution.storage_capacity import ImportWaitReason
    from lyraflock_server.native import operation_runtime

    ref = "0195b623-2a7e-7001-8000-000000000001"
    manager = _manager(ready_imports=(ref,), task_types=(), build_required=False)
    progress = OperationProgressV1(OperationProgressPhaseV1.RUNNING, True, OperationNextActionV1.WAIT,
                                   None, None, None, ())
    now = datetime.now(UTC)
    status = OperationStatusV1(
        ref, ref, OperationCommandTypeV1.IMPORT_PACKAGE_ACCEPT, OperationStateV1.ACCEPTED,
        None, None, now, None, OperationStatusDetailV1({"progress": progress.to_json_object()}), now,
    )
    clock = [0]
    monkeypatch.setattr(knowledge, "monotonic", lambda: clock[0])
    helper = AsyncMock(side_effect=[ImportWaitReason.STORAGE.value.encode(), b""])
    monkeypatch.setattr(operation_runtime, "invoke_operation_helper", helper)
    assert asyncio.run(manager.resume(status)) is ImportWaitReason.STORAGE
    observed = OperationView.from_status(status, manager.import_wait_reason)
    assert observed.progress.phase is OperationProgressPhaseV1.QUEUED
    assert observed.progress.reason_code == ImportWaitReason.STORAGE
    assert asyncio.run(manager.resume(status)) is ImportWaitReason.STORAGE
    helper.assert_awaited_once()
    clock[0] += 30
    assert manager.import_wait_reason is None
    assert asyncio.run(manager.resume(status)) is None
    assert helper.await_count == 2


def test_claimed_build_cannot_restart_but_unclaimed_build_can(monkeypatch: pytest.MonkeyPatch) -> None:
    """数据库已绑定进程身份的构建不能由页面重启；尚未领取的原操作仍可继续。"""
    from business_workbench.management_contracts import KnowledgeManagementError
    from lyraflock_server.native import operation_runtime

    manager = _manager()
    calls: list[bool] = []

    async def helper(_arguments: tuple[str, ...], *, helper_path: Path, inspect: bool = False) -> bytes:
        calls.append(inspect)
        if inspect:
            return b'{"scope":"operation","state":"stopped","reason":"vector_build_database_state_unknown"}'
        return b""

    monkeypatch.setattr(operation_runtime, "invoke_operation_helper", helper)
    instant = datetime.now(UTC)
    ref = "0195b623-2a7e-7001-8000-000000000001"
    for reason in ("build_worker_claimed", None):
        progress = OperationProgressV1(OperationProgressPhaseV1.RUNNING, True, OperationNextActionV1.WAIT,
                                       None, reason, None, ())
        status = OperationStatusV1(ref, ref, OperationCommandTypeV1.KNOWLEDGE_VERSION_BUILD,
            OperationStateV1.RUNNING, None, None, instant, None,
            OperationStatusDetailV1({"progress": progress.to_json_object()}), instant)
        assert asyncio.run(manager.execution(status))[0].can_resume is (reason is None)
        if reason:
            with pytest.raises(KnowledgeManagementError, match="knowledge_build_attempt_requires_cancel"):
                asyncio.run(manager.resume(status))
            assert all(calls)
        else:
            asyncio.run(manager.resume(status))
            assert calls[-1] is False


def test_build_waits_for_qdrant_setup_before_starting_processing(monkeypatch: pytest.MonkeyPatch) -> None:
    """只唤醒当前可执行的前置任务；其完成后的同轮数据库提示再唤醒构建。"""
    from lyraflock_server.native import operation_runtime

    calls: list[tuple[str, ...]] = []

    async def helper(arguments: tuple[str, ...], *, helper_path: Path, inspect: bool = False) -> bytes:
        assert not inspect
        calls.append(arguments)
        return b""

    monkeypatch.setattr(operation_runtime, "invoke_operation_helper", helper)
    ref = "0195b623-2a7e-7001-8000-000000000001"
    instant = datetime.now(UTC)
    progress = OperationProgressV1(OperationProgressPhaseV1.RUNNING, True, OperationNextActionV1.WAIT,
                                   None, None, None, (OutboxTaskTypeV1.QDRANT_CONTROL,))
    status = OperationStatusV1(ref, ref, OperationCommandTypeV1.KNOWLEDGE_VERSION_BUILD,
        OperationStateV1.RUNNING, None, None, instant, None,
        OperationStatusDetailV1({"progress": progress.to_json_object()}), instant)
    manager = _manager(task_types=(OutboxTaskTypeV1.QDRANT_CONTROL,), build_required=False)

    asyncio.run(manager.resume(status))
    assert calls == [("maintenance",)]


@pytest.mark.parametrize("command,can_resume", [
    (OperationCommandTypeV1.BUILD_ATTEMPT_CANCEL, True),
    (OperationCommandTypeV1.SPACE_CLOSE, False),
])
def test_continuation_hint_requires_supported_management_command(
    monkeypatch: pytest.MonkeyPatch, command: OperationCommandTypeV1, can_resume: bool,
) -> None:
    """取消构建可继续其清理；仅有后台任务不能为未开放的命令增加管理入口。"""
    from lyraflock_server.native import operation_runtime

    async def helper(_arguments: tuple[str, ...], *, helper_path: Path, inspect: bool = False) -> bytes:
        assert inspect
        return b'{"scope":"maintenance","state":"stopped"}'

    monkeypatch.setattr(operation_runtime, "invoke_operation_helper", helper)
    progress = OperationProgressV1(OperationProgressPhaseV1.CLEANING, True, OperationNextActionV1.WAIT,
        None, None, None, (OutboxTaskTypeV1.DELETION,))
    instant = datetime.now(UTC)
    ref = "0195b623-2a7e-7001-8000-000000000001"
    status = OperationStatusV1(ref, ref, command, OperationStateV1.RUNNING, None, None, instant, None,
        OperationStatusDetailV1({"progress": progress.to_json_object()}), instant)
    manager = _manager()
    assert asyncio.run(manager.execution(status))[0].can_resume is can_resume


def test_workbench_observation_and_resume_use_the_control_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    """控制用例拒绝的计划不能被页面看到的 accepted 或停止进程重新放行。"""
    from business_workbench.management_contracts import KnowledgeManagementError
    from knowledge_base.application.control.operations import KnowledgeControlService
    from knowledge_base.domain.governance.control import AdministrativeProcessingKindV1
    from knowledge_base.domain.governance.operation_continuation import (
        OperationContinuationPlanV1,
        OperationProcessingActionV1,
    )
    from lyraflock_server.native import operation_runtime

    manager = _manager()
    ref = "0195b623-2a7e-7001-8000-000000000001"
    instant = datetime.now(UTC)
    progress = OperationProgressV1(OperationProgressPhaseV1.QUEUED, True, OperationNextActionV1.WAIT,
                                   None, None, None, ())
    status = OperationStatusV1(ref, ref, OperationCommandTypeV1.IMPORT_PACKAGE_ACCEPT,
        OperationStateV1.ACCEPTED, None, None, instant, None,
        OperationStatusDetailV1({"progress": progress.to_json_object()}), instant)
    plans: list[OperationStatusV1] = []
    calls: list[bool] = []

    def plan(_service: KnowledgeControlService, current: OperationStatusV1) -> OperationContinuationPlanV1:
        """模拟控制端口给出的明确拒绝，工作台只能映射该事实。"""
        plans.append(current)
        return OperationContinuationPlanV1((OperationProcessingActionV1(AdministrativeProcessingKindV1.IMPORT, ref),),
                                            "knowledge_operation_has_no_background_action")

    async def helper(arguments: tuple[str, ...], *, helper_path: Path, inspect: bool = False) -> bytes:
        calls.append(inspect)
        assert arguments == ("import", ref)
        return b'{"scope":"operation","state":"stopped"}'

    monkeypatch.setattr(KnowledgeControlService, "plan_continuation", plan)
    monkeypatch.setattr(operation_runtime, "invoke_operation_helper", helper)
    assert not asyncio.run(manager.execution(status))[0].can_resume
    with pytest.raises(KnowledgeManagementError, match="knowledge_operation_has_no_background_action"):
        asyncio.run(manager.resume(status))
    assert plans == [status, status] and calls == [True]


@pytest.mark.parametrize("state,wake", [
    (OperationStateV1.ACCEPTED, True),
    (OperationStateV1.RUNNING, True),
    (OperationStateV1.RESULT_UNKNOWN, True),
    (OperationStateV1.FAILED_RETRYABLE, False),
])
def test_idempotent_accept_uses_control_wake_decision(
    monkeypatch: pytest.MonkeyPatch, state: OperationStateV1, wake: bool,
) -> None:
    """重传受理沿原操作查询；可重试失败不自动唤醒，却仍允许管理员显式接续。"""
    from knowledge_base.application.control.operations import KnowledgeControlService
    from knowledge_base.domain.governance.control import (
        AdministrativeCommandRequestV1,
        AdministrativeCommandTypeV1,
        SourceReferencePayloadV1,
    )
    from lyraflock_server.native import operation_runtime

    manager = _manager()
    ref = "0195b623-2a7e-7001-8000-000000000001"
    instant = datetime.now(UTC)
    progress = OperationProgressV1(OperationProgressPhaseV1.CLEANING, True, OperationNextActionV1.WAIT,
                                   None, None, None, (OutboxTaskTypeV1.DELETION,))
    completed = state is OperationStateV1.FAILED_RETRYABLE
    status = OperationStatusV1(ref, ref, OperationCommandTypeV1.SOURCE_RECYCLE, state,
        bytes(32) if completed else None, "task_failed" if completed else None, instant,
        instant if completed else None, OperationStatusDetailV1({"progress": progress.to_json_object()}), instant)
    command = AdministrativeCommandRequestV1(ref, AdministrativeCommandTypeV1.SOURCE_RECYCLE,
                                             ref, 1, SourceReferencePayloadV1(ref))
    accepted: list[str] = []
    calls: list[tuple[str, ...]] = []

    class Origin:
        """只提供本例所需的主体与摘要登记，账户事务由独立用例核验。"""

        authority = ManagementAccessContextV1(
            AcceptedKnowledgeActorV1("workbench", "account_fixture", "fixture-org", ("fixture-dept",), (), ()),
            ManagementRoleV1.PLATFORM_ADMIN,
        )

        async def bind(self, operation_ref: str, request_digest: bytes) -> None:
            assert operation_ref == ref and request_digest == command.request_digest

    origin = Origin()

    async def accept(_service: KnowledgeControlService, request: AdministrativeCommandRequestV1,
                     *, caller_uid: int, authority: ManagementAccessContextV1) -> OperationStatusV1:
        assert request is command and caller_uid == 10001 and authority is origin.authority
        accepted.append(request.operation_ref)
        return status

    async def helper(arguments: tuple[str, ...], *, helper_path: Path, inspect: bool = False) -> bytes:
        assert not inspect
        calls.append(arguments)
        return b""

    monkeypatch.setattr(KnowledgeControlService, "accept", accept)
    monkeypatch.setattr(operation_runtime, "invoke_operation_helper", helper)
    assert asyncio.run(manager.accept(command, origin=origin)) is status
    assert asyncio.run(manager.accept(command, origin=origin)) is status
    assert accepted == [ref, ref] and calls == ([("deletion",), ("deletion",)] if wake else [])
    if not wake:
        asyncio.run(manager.resume(status))
        assert calls == [("deletion",)]


def test_oci_content_broker_uses_verified_parser_and_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    """资料代理必须取得解析器的离线证明，并复用本次执行器核验出的镜像身份。"""
    from unittest.mock import Mock

    from knowledge_base.adapters.execution.content_task_broker_host import ContentBrokerArtifactsV1
    from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
    from knowledge_base.domain.governance.binding_identity import (
        KNOWLEDGE_DOCLING_WORKER_IMAGE_BINDING_ID_V1,
        KNOWLEDGE_PROJECT_SERVICE_IMAGE_BINDING_ID_V1,
    )
    from knowledge_base.ports.local_launcher import LocalCallerSourceV1
    from lyraflock_server.oci import task_installation as installation

    paths = Mock(spec=DeploymentPathsV1)
    digests = ["sha256:" + c * 64 for c in "12345"]
    evidence = {
        LocalCallerSourceV1.OCI_OPERATIONS.value: {"image_id": digests[0]},
        KNOWLEDGE_PROJECT_SERVICE_IMAGE_BINDING_ID_V1: {"final_linux_amd64_manifest_digest": digests[1]},
        KNOWLEDGE_DOCLING_WORKER_IMAGE_BINDING_ID_V1: dict(
            final_linux_amd64_manifest_digest=digests[2], parser_policy_digest=digests[3],
            offline_build_proof_digest=digests[4],
        ),
    }
    read = Mock(return_value=Mock(bindings={ref: Mock(evidence=row) for ref, row in evidence.items()}))
    factory = Mock()
    monkeypatch.setattr(installation.ExecutionImages, "read", read)
    monkeypatch.setattr(installation, "PosixContentTaskBrokerHostV1", factory)
    assert installation.installed_content_broker_host(paths) is factory.return_value
    read.assert_called_once_with(paths, parser_required=True)
    factory.assert_called_once_with(
        deployment_paths=paths,
        deployed_artifacts=ContentBrokerArtifactsV1("oci_content_task_broker", *digests),
    )
