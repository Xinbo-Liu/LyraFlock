"""验证资料导入/索引构建共用 broker 仍以 PostgreSQL 二读和 sealed 输入为真源。"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Never

import pytest

from agent_contracts.knowledge.analysis import AcceptedKnowledgeActorV1
from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from knowledge_base.adapters.build import build_broker_client as broker_client_adapter
from knowledge_base.adapters.build.build_broker_client import PosixBuildControlBrokerV1, PosixImportBuildDispatchV1
from knowledge_base.adapters.execution.linux_launcher import (
    PosixInvocationScopedTaskBrokerV1,
    PosixLauncherContextReaderV1,
)
from knowledge_base.application.build.operation_runner import (
    KnowledgeVersionBuildProcessingError,
    KnowledgeVersionBuildProcessingServiceV1,
    KnowledgeVersionBuildWorkerServiceV1,
)
from knowledge_base.application.build.vector_index_attempt import VectorIndexBuildAttemptStateUnknown
from knowledge_base.domain.build.build_broker import (
    ImportBuildIdentityContextBindingV1,
    ImportBuildOperationKindV1,
    ImportBuildWorkerInputV1,
    ImportPackageIdentityContextBindingV1,
    KnowledgeBuildIdentityContextBindingV1,
    parse_import_build_worker_input_v1,
)
from knowledge_base.domain.execution.local_launcher import (
    LocalCommandFamilyV1,
    LocalLauncherContractError,
    LocalLauncherFailure,
    OneShotBrokerActionV1,
    OneShotBrokerRequestV1,
    OneShotDirectTaskTypeV1,
)
from knowledge_base.domain.execution.storage_capacity import StorageCapacityProfileV1
from knowledge_base.domain.governance.control import (
    KnowledgeVersionBuildProcessingRequestV1,
    OperationCommandTypeV1,
    OperationStateV1,
    OperationStatusDetailV1,
    OperationStatusV1,
)
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1, ManagementRoleV1
from knowledge_base.domain.governance.outbox import QdrantControlActionV1
from knowledge_base.ports.build_finalization import BuildFinalizationDeferred
from knowledge_base.ports.local_launcher import OneShotBrokerExchangeResultV1

_OPERATION_REF = "018f0a12-3456-7abc-8123-456789abcdef"
_SPACE_REF = "018f0a12-3457-7abc-8123-456789abcdef"
_VERSION_REF = "018f0a12-3458-7abc-8123-456789abcdef"
_ATTEMPT_REF = "018f0a12-3459-7abc-8123-456789abcdef"
_CREDENTIAL_REF = "018f0a12-345a-7abc-8123-456789abcdef"
_CREATE_TASK_REF = "018f0a12-345b-7abc-8123-456789abcdef"
_CREDENTIAL_TASK_REF = "018f0a12-345c-7abc-8123-456789abcdef"
_LAUNCHER_REF = "018f0a12-345d-7abc-8123-456789abcdef"
_SOURCE_DIGEST = "sha256:" + "1a" * 32
_BUILD_DIGEST = "sha256:" + "2b" * 32
_OTHER_BUILD_DIGEST = "sha256:" + "3c" * 32
_BASELINE_DIGEST = "sha256:" + "4d" * 32
_MANIFEST_DIGEST = "sha256:" + "5e" * 32
_NOW = datetime(2026, 8, 31, 8, 0, tzinfo=UTC)


def _status(*, build_digest: str = _BUILD_DIGEST, prerequisite_state: str = "succeeded") -> OperationStatusV1:
    collection_ref = "kb_" + _SPACE_REF.replace("-", "") + "_" + _ATTEMPT_REF.replace("-", "")
    return OperationStatusV1(
        operation_ref=_OPERATION_REF,
        space_ref=_SPACE_REF,
        command_type=OperationCommandTypeV1.KNOWLEDGE_VERSION_BUILD,
        state=OperationStateV1.RUNNING,
        result_digest=None,
        failure_code=None,
        accepted_at=_NOW,
        completed_at=None,
        status_detail=OperationStatusDetailV1(
            {
                "build_setup_tasks": [
                    {
                        "outbox_ref": _CREATE_TASK_REF,
                        "task_type": "kb-qdrant-control-once",
                        "action_code": QdrantControlActionV1.BUILD_COLLECTION_CREATE.value,
                        "state": prerequisite_state,
                        "retry_pending": False,
                        "reconciliation_required": False,
                    },
                    {
                        "outbox_ref": _CREDENTIAL_TASK_REF,
                        "task_type": "kb-qdrant-control-once",
                        "action_code": QdrantControlActionV1.WRITER_CREDENTIAL_ISSUE.value,
                        "state": prerequisite_state,
                        "retry_pending": False,
                        "reconciliation_required": False,
                    },
                ],
                "knowledge_version": {
                    "knowledge_version_ref": _VERSION_REF,
                    "source_snapshot_ref": _SOURCE_DIGEST,
                    "build_input_digest": build_digest,
                    "built_access_revision": "7",
                    "state": "building",
                    "state_revision": "1",
                },
                "build_attempt": {
                    "attempt_ref": _ATTEMPT_REF,
                    "knowledge_version_ref": _VERSION_REF,
                    "collection_ref": collection_ref,
                    "writer_credential_ref": _CREDENTIAL_REF,
                    "credential_expires_at": "2026-09-01T08:00:00.000000Z",
                    "state": "running",
                },
            }
        ),
        observed_at=_NOW + timedelta(seconds=1),
    )


def _binding(*, build_digest: str = _BUILD_DIGEST) -> KnowledgeBuildIdentityContextBindingV1:
    detail = _status(build_digest=build_digest).status_detail.to_json_object()
    attempt = detail["build_attempt"]
    assert isinstance(attempt, dict)
    return KnowledgeBuildIdentityContextBindingV1(
        operation_ref=_OPERATION_REF,
        space_ref=_SPACE_REF,
        knowledge_version_ref=_VERSION_REF,
        attempt_ref=_ATTEMPT_REF,
        source_snapshot_ref=_SOURCE_DIGEST,
        build_input_digest=build_digest,
        built_access_revision=7,
        collection_ref=str(attempt["collection_ref"]),
        writer_credential_ref=_CREDENTIAL_REF,
        credential_expires_at=datetime(2026, 9, 1, 8, 0, tzinfo=UTC),
        qdrant_setup_tasks={
            QdrantControlActionV1.BUILD_COLLECTION_CREATE.value: _CREATE_TASK_REF,
            QdrantControlActionV1.WRITER_CREDENTIAL_ISSUE.value: _CREDENTIAL_TASK_REF,
        },
    )


def _task_input() -> ImportBuildWorkerInputV1:
    return ImportBuildWorkerInputV1(
        launcher_invocation_ref=_LAUNCHER_REF,
        task_code=OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER,
        candidate_lock_digest=_BASELINE_DIGEST,
        version_manifest_digest=_MANIFEST_DIGEST,
        host_boot_id="12345678-1234-4234-8234-123456789abc",
        preclaim_boottime_ns=1_000_000_000,
        profile_deadline_boottime_ns=692_500_000_000_000,
        operation_deadline_boottime_ns=72_001_000_000_000,
        operation_kind=ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD,
        authority_binding=_binding(),
    )


class _StatusReader:
    def __init__(self, *statuses: OperationStatusV1) -> None:
        self._statuses = list(statuses)

    async def read_operation_status(self, operation_ref: str) -> OperationStatusV1:
        assert operation_ref == _OPERATION_REF
        if not self._statuses:
            raise AssertionError("发生了未登记的数据库重读")
        return self._statuses.pop(0)


class _Dispatcher:
    def __init__(self) -> None:
        self.calls: list[ImportBuildIdentityContextBindingV1] = []

    async def launch(self, binding: ImportBuildIdentityContextBindingV1) -> None:
        self.calls.append(binding)


class _WakeAcknowledger:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[tuple[str, str]] = []
        self.deferred: list[str] = []
        self.fail = fail
        self.closed = False

    async def acknowledge(self, *, operation_ref: str, operation_state: str) -> None:
        self.calls.append((operation_ref, operation_state))
        if self.fail:
            raise LocalLauncherFailure("broker_build_wake_ack_unavailable")

    async def defer(self, *, operation_ref: str) -> None:
        self.deferred.append(operation_ref)

    def close(self) -> None:
        self.closed = True


def _terminal_status(state: OperationStateV1 = OperationStateV1.SUCCEEDED) -> OperationStatusV1:
    return replace(
        _status(), state=state, result_digest=b"\x01" * 32, completed_at=_NOW,
        failure_code=("build_failed" if state is not OperationStateV1.SUCCEEDED else None),
    )


def test_build_wake_ack_only_after_authoritative_terminal_read() -> None:
    """撤权在途不 ACK；同一操作终态才经 broker 删除持久唤醒标记。"""

    status = _status()
    detail = status.status_detail.to_json_object()
    attempt = detail["build_attempt"]
    assert isinstance(attempt, dict)
    attempt["state"] = "revoking"
    pending = replace(status, status_detail=OperationStatusDetailV1(detail))

    class PendingFinalizer:
        async def finalize(self, *, operation_ref: str, attempt_ref: str) -> None:
            assert (operation_ref, attempt_ref) == (_OPERATION_REF, _ATTEMPT_REF)
            raise BuildFinalizationDeferred("build_finalization_cleanup_pending")

    acknowledger = _WakeAcknowledger()
    service = KnowledgeVersionBuildProcessingServiceV1(
        status_reader=_StatusReader(pending, _terminal_status()), dispatcher=_Dispatcher(),
        finalizer=PendingFinalizer(), wake_acknowledger=acknowledger,
    )
    request = KnowledgeVersionBuildProcessingRequestV1(operation_ref=_OPERATION_REF)
    assert asyncio.run(service.run(request, caller_uid=0)).state is OperationStateV1.RUNNING
    assert acknowledger.calls == []
    assert acknowledger.deferred == [_OPERATION_REF]
    assert acknowledger.closed
    assert asyncio.run(service.run(request, caller_uid=0)).state is OperationStateV1.SUCCEEDED
    assert acknowledger.calls == [(_OPERATION_REF, "succeeded")]


def test_actor_probe_and_terminal_feedback_keep_one_ordered_broker_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """主体复核之后仍可确认终态；不得提前关闭唯一连接或重置序号。"""
    requests: list[OneShotBrokerRequestV1] = []

    class Transport:
        closed = False

        def exchange(
            self, request: OneShotBrokerRequestV1, *, input_fd: int | None = None,
        ) -> OneShotBrokerExchangeResultV1:
            assert not self.closed and input_fd is None
            assert request.sequence == len(requests) + 1
            requests.append(request)
            return OneShotBrokerExchangeResultV1(
                result={"authority": ManagementAccessContextV1(
                    AcceptedKnowledgeActorV1("workbench", "owner", "org-a", (), (), ("knowledge:write",)),
                    ManagementRoleV1.ORGANIZATION_ADMIN,
                ).to_json_object()} if len(requests) == 1 else {"acknowledged": True},
                response_descriptor_fd=None,
            )

        def acknowledge_response_descriptor(self) -> None:
            pytest.fail("身份与终态反馈不传递描述符")

        def close(self) -> None:
            self.closed = True

    # 只隔离已验证的上下文文件读取；真实请求类型与连接序列完整运行。
    monkeypatch.setattr(PosixLauncherContextReaderV1, "read_context", lambda _self: b"{}")
    monkeypatch.setattr(
        broker_client_adapter, "parse_launcher_context_v1", lambda _data: SimpleNamespace(invocation_ref=_LAUNCHER_REF),
    )
    transport = Transport()
    broker = PosixBuildControlBrokerV1(transport=transport)

    async def run() -> None:
        try:
            authority = await broker.resolve(operation_ref=_OPERATION_REF, request_digest=_SOURCE_DIGEST)
            assert authority is not None and authority.actor.user_account_ref == "owner"
            await broker.acknowledge(operation_ref=_OPERATION_REF, operation_state="succeeded")
        finally:
            broker.close()

    asyncio.run(run())
    assert [request.action_code for request in requests] == [
        OneShotBrokerActionV1.RESOLVE_OPERATION_AUTHORITY, OneShotBrokerActionV1.ACK_BUILD_WAKE,
    ]
    assert transport.closed


def test_build_wake_ack_failure_preserves_retryable_terminal_processing() -> None:
    """ACK 失败不能伪报处理完成；标记供下一次定时唤醒重试。"""

    service = KnowledgeVersionBuildProcessingServiceV1(
        status_reader=_StatusReader(_terminal_status()), dispatcher=_Dispatcher(),
        wake_acknowledger=_WakeAcknowledger(fail=True),
    )
    with pytest.raises(KnowledgeVersionBuildProcessingError, match="knowledge_version_build_wake_ack_unavailable"):
        asyncio.run(service.run(KnowledgeVersionBuildProcessingRequestV1(operation_ref=_OPERATION_REF), caller_uid=0))


def test_broker_ack_is_bound_to_exact_build_operation_and_terminal_state() -> None:
    """其他命令族、其他操作和在途状态均不能删除构建唤醒标记。"""

    class Engine:
        def __init__(self) -> None:
            self.acknowledged: list[str] = []
            self.deferred: list[str] = []

        def ack_build_wake(self, operation_ref: str, *, expected_generation: int | None) -> None:
            assert expected_generation == 3
            self.acknowledged.append(operation_ref)

        def defer_build_wake(self, operation_ref: str, *, expected_generation: int | None) -> None:
            assert expected_generation == 3
            self.deferred.append(operation_ref)

    engine = Engine()
    broker = object.__new__(PosixInvocationScopedTaskBrokerV1)
    # 故障注入替身：本用例只执行 ACK 分派，最小引擎仅实现该动作。
    broker._engine = engine  # type: ignore[assignment]
    broker._command_family = LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING
    broker._processing_operation_ref = _OPERATION_REF
    broker._processing_marker_generation = 3

    def request(operation_ref: str, state: str) -> OneShotBrokerRequestV1:
        return OneShotBrokerRequestV1(
            launcher_invocation_ref=_LAUNCHER_REF, sequence=1,
            action_code=OneShotBrokerActionV1.ACK_BUILD_WAKE,
            arguments={"operation_ref": operation_ref, "operation_state": state},
        )

    with pytest.raises(LocalLauncherContractError):
        request(_OPERATION_REF, "running")
    with pytest.raises(LocalLauncherFailure, match="broker_build_wake_ack_invalid"):
        broker._handle_request_v1(request(_SPACE_REF, "succeeded"), ())  # noqa: SLF001
    broker._command_family = LocalCommandFamilyV1.INTERNAL_MAINTENANCE
    with pytest.raises(LocalLauncherFailure, match="broker_build_wake_ack_not_permitted"):
        broker._handle_request_v1(request(_OPERATION_REF, "succeeded"), ())  # noqa: SLF001
    broker._command_family = LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING
    assert broker._handle_request_v1(request(_OPERATION_REF, "succeeded"), ()) == (  # noqa: SLF001
        {"acknowledged": True}, None,
    )
    assert engine.acknowledged == [_OPERATION_REF]

    defer_request = OneShotBrokerRequestV1(
        launcher_invocation_ref=_LAUNCHER_REF, sequence=1,
        action_code=OneShotBrokerActionV1.DEFER_BUILD_WAKE,
        arguments={"operation_ref": _OPERATION_REF},
    )
    wrong_defer = OneShotBrokerRequestV1(
        launcher_invocation_ref=_LAUNCHER_REF, sequence=1,
        action_code=OneShotBrokerActionV1.DEFER_BUILD_WAKE,
        arguments={"operation_ref": _SPACE_REF},
    )
    with pytest.raises(LocalLauncherFailure, match="broker_build_wake_defer_invalid"):
        broker._handle_request_v1(wrong_defer, ())  # noqa: SLF001
    broker._command_family = LocalCommandFamilyV1.INTERNAL_MAINTENANCE
    with pytest.raises(LocalLauncherFailure, match="broker_build_wake_defer_not_permitted"):
        broker._handle_request_v1(defer_request, ())  # noqa: SLF001
    broker._command_family = LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING
    assert broker._handle_request_v1(defer_request, ()) == ({"deferred": True}, None)  # noqa: SLF001
    assert engine.deferred == [_OPERATION_REF]


@pytest.mark.parametrize("failure", ("failed", "missing", "single_writer", "mixed", "duplicate", "revoke"))
def test_control_rejects_failed_qdrant_prerequisites_before_dispatch(failure: str) -> None:
    """失败、缺项或越界的前置任务均不能被当作短暂排队或完整 setup。"""
    status = _status(prerequisite_state="failed" if failure == "failed" else "succeeded")
    detail = status.status_detail.to_json_object()
    tasks = detail["build_setup_tasks"]
    assert isinstance(tasks, list)
    assert len(tasks) == 2
    assert all(isinstance(task, dict) for task in tasks)
    if failure == "missing":
        tasks.pop()
    elif failure == "single_writer":
        tasks.pop(0)
    elif failure == "mixed":
        tasks[1]["prepare_collection"] = True
    elif failure == "duplicate":
        tasks[1]["action_code"] = tasks[0]["action_code"]
    elif failure == "revoke":
        tasks[1]["action_code"] = QdrantControlActionV1.WRITER_CREDENTIAL_REVOKE.value
    status = replace(status, status_detail=OperationStatusDetailV1(detail))
    dispatcher = _Dispatcher()
    service = KnowledgeVersionBuildProcessingServiceV1(
        status_reader=_StatusReader(status),
        dispatcher=dispatcher,
    )

    with pytest.raises(KnowledgeVersionBuildProcessingError) as raised:
        asyncio.run(
            service.run(
                KnowledgeVersionBuildProcessingRequestV1(operation_ref=_OPERATION_REF),
                caller_uid=0,
            )
        )

    assert raised.value.failure_code == "build_qdrant_setup_incomplete"
    assert dispatcher.calls == []


def test_control_releases_slot_for_qdrant_setup_then_dispatches_on_followup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未领取时释放控制地址；同一操作已领取前置工作时等待真实回执再派发。"""
    async def forbidden_sleep(_seconds: float) -> Never:
        raise AssertionError("持有控制槽位期间不能等待 Qdrant 前置任务")

    monkeypatch.setattr(asyncio, "sleep", forbidden_sleep)
    def combined(status: OperationStatusV1) -> OperationStatusV1:
        detail = status.status_detail.to_json_object()
        tasks = detail["build_setup_tasks"]
        assert isinstance(tasks, list)
        for task in tasks:
            assert isinstance(task, dict)
            if task["action_code"] == "writer_credential_issue":
                detail["build_setup_tasks"] = [dict(task, prepare_collection=True)]
                break
        else:
            raise AssertionError("构建前置任务缺少写入凭据")
        return replace(status, status_detail=OperationStatusDetailV1(detail))

    dispatcher = _Dispatcher()
    service = KnowledgeVersionBuildProcessingServiceV1(
        status_reader=_StatusReader(
            combined(_status(prerequisite_state="pending")), combined(_status(prerequisite_state="running")),
            combined(_status()), combined(_status()),
        ),
        dispatcher=dispatcher,
    )

    pending = asyncio.run(service.run(
        KnowledgeVersionBuildProcessingRequestV1(operation_ref=_OPERATION_REF), caller_uid=0,
    ))
    setup_tasks = pending.status_detail.to_json_object()["build_setup_tasks"]
    assert isinstance(setup_tasks, list) and setup_tasks
    setup_task = setup_tasks[0]
    assert isinstance(setup_task, dict) and setup_task["state"] == "pending"
    assert dispatcher.calls == []

    waits = []
    async def completed_on_other_address(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", completed_on_other_address)
    result = asyncio.run(service.run(
        KnowledgeVersionBuildProcessingRequestV1(operation_ref=_OPERATION_REF), caller_uid=0,
    ))

    assert len(waits) == 1
    assert dispatcher.calls == [replace(_binding(), qdrant_setup_tasks={
        "writer_credential_issue": _binding().qdrant_setup_tasks["writer_credential_issue"],
    })]
    assert result.operation_ref == _OPERATION_REF


def test_finalization_failure_keeps_safe_cause_through_control_cli(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """收尾失败保留最内层位置；稳定退出码不变，异常正文和私有路径不能泄漏。"""
    from agent_contracts.observability.failure_location import is_failure_location_record_v1
    from knowledge_base import composition
    from knowledge_base.cli.kbctl import main

    status = _status()
    detail = status.status_detail.to_json_object()
    attempt = detail["build_attempt"]
    assert isinstance(attempt, dict)
    attempt["state"] = "revoking"
    status = replace(status, status_detail=OperationStatusDetailV1(detail))

    class FailingFinalizer:
        async def finalize(self, *, operation_ref: str, attempt_ref: str) -> None:
            assert (operation_ref, attempt_ref) == (_OPERATION_REF, _ATTEMPT_REF)
            raise FileNotFoundError(2, "private content and credential", "/private/document")

    dispatcher = _Dispatcher()
    service = KnowledgeVersionBuildProcessingServiceV1(
        status_reader=_StatusReader(status), dispatcher=dispatcher, finalizer=FailingFinalizer(),
    )

    async def execute(
        _invocation: object,
        *,
        application_factory: object,
        launcher: object,
        execution_envelope: bool,
    ) -> str:
        """在真实 run_kbctl_v1 异常归一化层之下触发同一构建收尾故障。"""

        del application_factory, launcher
        assert execution_envelope is True
        await service.run(KnowledgeVersionBuildProcessingRequestV1(operation_ref=_OPERATION_REF), caller_uid=0)
        raise AssertionError("收尾失败不能形成成功输出")

    monkeypatch.setattr(composition, "build_container_launcher_runtime_provider_v1", lambda: object())
    monkeypatch.setattr(composition, "build_kbctl_application_factory_v1", lambda: object())
    monkeypatch.setattr(composition, "execute_kbctl_invocation_v1", execute)
    assert main(("internal", "process-knowledge-version-build", "--operation-ref", _OPERATION_REF)) == 65
    captured = capsys.readouterr()
    records = [json.loads(line) for line in captured.err.splitlines()]
    assert records[0] == {"failure_code": "knowledge_version_build_finalization_not_ready"}
    assert is_failure_location_record_v1(records[1])
    assert records[1]["causes"][-1]["exception_type"] == "FileNotFoundError"
    assert records[1]["causes"][-1]["function"] == "finalize"
    assert records[1]["causes"][-1]["errno"] == 2
    assert "private" not in captured.err and captured.out == "" and dispatcher.calls == []


def test_sealed_payload_rejects_authority_mutation_and_free_form_capabilities() -> None:
    """验证密封任务载荷拒绝权限变更和自由格式能力字段。"""
    task_input = _task_input()
    document = json.loads(task_input.canonical_bytes)
    assert isinstance(document, dict)
    serialized = task_input.canonical_bytes.decode("utf-8")
    for forbidden in ("host_path", "container_path", "secret", "password", "argv"):
        assert forbidden not in serialized.casefold()
    authority = document["authority_binding"]
    assert isinstance(authority, dict)
    authority["build_input_digest"] = _OTHER_BUILD_DIGEST

    with pytest.raises(KnowledgeContractError, match="摘要不一致"):
        parse_import_build_worker_input_v1(canonical_json_bytes_v1(document))


def test_worker_unknown_database_result_keeps_safe_root_cause() -> None:
    """跨工作器错误映射保留实际断点，公开故障码不变且不会输出异常正文。"""
    from agent_contracts.observability.failure_location import failure_location_record_v1

    class Runner:
        async def run(self, request: object) -> Never:
            """模拟数据库调用结果未知，保留底层失败供安全位置投影。"""
            try:
                raise OSError(5, "synthetic private database input")
            except OSError as error:
                raise VectorIndexBuildAttemptStateUnknown() from error

    class Provider:
        @asynccontextmanager
        async def open_runner(self, **_arguments: object) -> AsyncIterator[Runner]:
            """沿正常 provider 协议提供失败运行器。"""
            yield Runner()

    service = KnowledgeVersionBuildWorkerServiceV1(
        runner_provider=Provider(), worker_start_ref_factory=lambda: _LAUNCHER_REF, monotonic_ns=lambda: 2_000_000_000,
    )
    with pytest.raises(KnowledgeVersionBuildProcessingError) as caught:
        asyncio.run(service.run(_task_input()))
    assert caught.value.failure_code == "vector_build_database_state_unknown"
    location = failure_location_record_v1(caught.value)
    causes = location["causes"]
    assert isinstance(causes, list) and isinstance(causes[-1], dict)
    assert causes[-1]["exception_type"] == "OSError"
    assert causes[-1]["errno"] == 5
    assert "private" not in json.dumps(location)


@pytest.mark.parametrize(
    ("binding", "expected_kind", "runtime_seconds"),
    [
        (
            ImportPackageIdentityContextBindingV1(
                operation_ref=_OPERATION_REF,
                space_ref=_SPACE_REF,
                manifest_digest=_SOURCE_DIGEST,
            ),
            ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING,
            691_200,
        ),
        (_binding(), ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD, 72_000),
    ],
)
def test_direct_worker_reuses_standard_preflight_launch_protocol(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    binding: ImportBuildIdentityContextBindingV1,
    expected_kind: ImportBuildOperationKindV1,
    runtime_seconds: int,
) -> None:
    """两类父工作仅以内层 operation_kind 区分，外层始终是同一标准 direct producer。"""

    requests: list[OneShotBrokerRequestV1] = []
    inputs: list[ImportBuildWorkerInputV1] = []

    class Transport:
        closed = False

        def exchange(
            self,
            request: OneShotBrokerRequestV1,
            *,
            input_fd: int | None = None,
        ) -> OneShotBrokerExchangeResultV1:
            requests.append(request)
            if request.action_code is OneShotBrokerActionV1.PREFLIGHT:
                assert input_fd is None
                return OneShotBrokerExchangeResultV1(
                    result={
                        "dispatch_ticket": "a" * 43,
                        "task_code": "kb-import-build-worker",
                        "dispatch_mode": "launch_once",
                        "authenticated_peer_pid": 1,
                        "next_sequence": 2,
                        "producer_artifact_digest": _BASELINE_DIGEST,
                        "producer_profile_digest": _MANIFEST_DIGEST,
                        "task_result_profile_id": "direct-worker-host-supervision-v1",
                        "candidate_lock_digest": _BASELINE_DIGEST,
                        "version_manifest_digest": _MANIFEST_DIGEST,
                        "profile_runtime_seconds": 691_200,
                        "host_boot_id": "12345678-1234-4234-8234-123456789abc",
                        "preclaim_boottime_ns": "1000000000",
                        "profile_deadline_boottime_ns": "691501000000000",
                    },
                    response_descriptor_fd=None,
                )
            assert input_fd is not None
            size = os.fstat(input_fd).st_size
            os.lseek(input_fd, 0, os.SEEK_SET)
            inputs.append(parse_import_build_worker_input_v1(os.read(input_fd, size)))
            return OneShotBrokerExchangeResultV1(
                result={"dispatch_ref": _BASELINE_DIGEST, "container_id": "a" * 64},
                response_descriptor_fd=None,
            )

        def acknowledge_response_descriptor(self) -> None:
            raise AssertionError("direct LAUNCH 不返回描述符")

        def close(self) -> None:
            self.closed = True

    def staged_descriptor(payload: bytes) -> int:
        path = tmp_path / "direct-input.json"
        path.write_bytes(payload)
        return os.open(path, os.O_RDONLY)

    transport = Transport()
    monkeypatch.setattr(broker_client_adapter, "_sealed_input_descriptor_v1", staged_descriptor)
    dispatcher = PosixImportBuildDispatchV1(transport=transport)
    dispatcher._preflight_and_launch_v1(  # noqa: SLF001
        binding,
        expected_kind,
        runtime_seconds,
        _LAUNCHER_REF,
        _BASELINE_DIGEST,
        _MANIFEST_DIGEST,
        StorageCapacityProfileV1.DEVELOPMENT_WORKBENCH,
    )

    assert [request.action_code for request in requests] == [
        OneShotBrokerActionV1.PREFLIGHT,
        OneShotBrokerActionV1.LAUNCH,
    ]
    assert set(requests[1].arguments) == {"dispatch_ticket", "input_digest", "operation_ref"}
    assert inputs[0].operation_kind is expected_kind
    assert inputs[0].storage_capacity_profile is StorageCapacityProfileV1.DEVELOPMENT_WORKBENCH
    assert inputs[0].input_digest != replace(
        inputs[0], storage_capacity_profile=StorageCapacityProfileV1.PRODUCTION,
    ).input_digest
    assert inputs[0].operation_deadline_boottime_ns == 1_000_000_000 + runtime_seconds * 1_000_000_000
    assert transport.closed is True
