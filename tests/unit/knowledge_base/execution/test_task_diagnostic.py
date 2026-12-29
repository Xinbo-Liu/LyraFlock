"""验证缺失旧 producer 时的独立诊断身份、只读工具与原调度边界。"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.execution import linux_launcher as broker_adapter
from knowledge_base.adapters.execution import linux_task_engine as engine_adapter
from knowledge_base.adapters.execution import task_records as _records
from knowledge_base.adapters.execution import task_runtime_files as _task_files
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1
from knowledge_base.application.control.outbox_scheduler import InternalControlScheduler
from knowledge_base.domain.execution.local_launcher import (
    LocalLauncherFailure,
    OneShotBrokerActionV1,
    OneShotBrokerRequestV1,
    OneShotDispatchModeV1,
    OneShotPreflightResultV1,
)
from knowledge_base.domain.execution.task_diagnostic import (
    TaskDiagnosticRequestV1,
    require_task_diagnostic_observation_v1,
)
from knowledge_base.domain.governance.access_change import ACCESS_CHANGE_PUBLISH_TASK_UID_V1
from knowledge_base.domain.governance.outbox import (
    OutboxClaimActionV1,
    OutboxTaskCompletionV1,
    OutboxTaskStateV1,
    OutboxTaskTypeV1,
    OutboxTaskV1,
)
from knowledge_base.ports.local_launcher import (
    OneShotAuthoritativeObservationResultV1,
    OneShotHostObservationQueryV1,
    OneShotHostObservationResultV1,
    OneShotProducerProfileV1,
    TaskDiagnosticSpecV1,
)
from knowledge_base.ports.outbox import OneShotTaskPreflightV1, TaskDiagnosticPreflightV1
from knowledge_base.workers import one_shot_files
from tests.repository_test_support import REPOSITORY_ROOT
from tests.unit.knowledge_base.governance import _access_change_repository_test_support as fixtures
from tests.unit.knowledge_base.governance import _outbox_control_test_support as scheduling


def _request(task_type: OutboxTaskTypeV1 = OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH) -> TaskDiagnosticRequestV1:
    """复用原真实十字段访问记录，仅提取诊断所需的旧领取身份。"""
    task = fixtures._task()
    raw = fixtures._record().canonical_bytes
    if task_type is OutboxTaskTypeV1.QDRANT_CONTROL:
        raw = canonical_json_bytes_v1({
            "action_code": "writer_credential_issue",
            "collection_ref": "kb_" + "a" * 32 + "_" + "b" * 32,
            "target_ref": task.operation_ref, "attempt_ref": task.operation_ref,
            "writer_credential_ref": task.operation_ref,
        })
    return TaskDiagnosticRequestV1(
        task.outbox_ref, task.operation_ref, 1, task.database_claimed_at, raw, task_type,
    )


def _identity(request: TaskDiagnosticRequestV1) -> dict[str, object]:
    """给独立本轮诊断固定当前时钟值，不填原 producer 锚点。"""
    return {
        "diagnostic_ref": "c" * 32,
        "request_digest": request.input_digest,
        "host_boot_id": fixtures._task().host_boot_id,
        "started_boottime_ns": "100",
        "deadline_boottime_ns": "900000000100",
    }


@pytest.mark.parametrize("field", ["host_boot_id", "preclaim_boottime_ns", "container_id"])
def test_diagnostic_request_rejects_old_producer_fields(field: str) -> None:
    """原记录可稳定往返，但添加旧运行身份必须在任何工具调用前拒绝。"""
    request = _request()
    assert TaskDiagnosticRequestV1.from_bytes(request.canonical_bytes) == request
    raw = json.loads(request.canonical_bytes)
    raw[field] = "invented"
    with pytest.raises(ValueError, match="fields_invalid"):
        TaskDiagnosticRequestV1.from_bytes(canonical_json_bytes_v1(raw))


@pytest.mark.parametrize("present", [False, True])
def test_diagnostic_worker_only_reads_and_keeps_separate_identity(
    monkeypatch: pytest.MonkeyPatch, present: bool
) -> None:
    """同一个工作器的固定诊断模式只调用只读适配器，输出不含 producer receipt。"""
    import knowledge_base.workers.access_change_publish_once as worker

    request = _request()
    identity = _identity(request)
    binding = fixtures._binding()
    result = (
        None
        if not present
        else {
            "space_ref": request.record().space_ref,
            "access_revision": "7",
            "record_digest": request.record().record_digest,
            "readback_digest": request.record().record_digest,
            "readback_matches": True,
            "repository_snapshot_ref": "a" * 64,
        }
    )
    context = {
        "schema_version": 1,
        "producer_artifact_digest": "sha256:" + "a" * 64,
        "producer_profile_digest": "sha256:" + "b" * 64,
        "task_result_profile_id": "access-change-publish",
        "sftp_binding": binding.to_json_object(),
        "diagnostic_identity": identity,
    }
    files = {
        one_shot_files.ONE_SHOT_INPUT_PATH_V1: request.canonical_bytes,
        one_shot_files.ONE_SHOT_PRODUCER_CONTEXT_PATH_V1: canonical_json_bytes_v1(context),
        Path("/run/secrets/sftp_known_hosts"): (
            (
                f"{binding.remote_host},{binding.remote_ip} ssh-ed25519 "
                f"{base64.b64encode(fixtures._KEY).decode()}\n"
            ).encode()
        ),
    }
    calls: list[str] = []
    written: list[bytes] = []

    def read_record(record: object, **_kwargs: object) -> object:
        assert record == request.record()
        calls.append("read")
        return result

    def boot(path: Path, **_kwargs: object) -> str:
        assert str(path).replace("\\", "/") == "/proc/sys/kernel/random/boot_id"
        return str(identity["host_boot_id"])

    def publish_forbidden(*_args: object, **_kwargs: object) -> None:
        pytest.fail("diagnostic attempted publication or producer receipt")

    def write(raw: bytes, *, observation: bool) -> None:
        assert observation
        written.append(raw)

    monkeypatch.setattr(worker, "read_fixed_worker_file_v1", lambda path, _limit, **_kw: files[path])
    monkeypatch.setattr(one_shot_files, "read_fixed_worker_file_v1", lambda path, _limit, **_kw: files[path])
    monkeypatch.setattr(Path, "read_text", boot)
    monkeypatch.setattr(worker, "_prepare_private_cache", lambda: None)
    monkeypatch.setattr(os, "geteuid", lambda: ACCESS_CHANGE_PUBLISH_TASK_UID_V1, raising=False)
    monkeypatch.setattr(time, "CLOCK_BOOTTIME", 7, raising=False)
    monkeypatch.setattr(time, "clock_gettime_ns", lambda _clock: 200, raising=False)
    monkeypatch.setattr(worker, "observe_access_change_record_v1", read_record)
    monkeypatch.setattr(worker, "publish_or_observe_access_change_v1", publish_forbidden)
    monkeypatch.setattr(worker, "worker_result_writer_v1", publish_forbidden)
    monkeypatch.setattr(one_shot_files, "write_fixed_worker_record_v1", write)
    monkeypatch.setattr(sys, "argv", ["worker", "--diagnose-task"])
    assert worker.main() == 0
    assert calls == ["read"]
    assert require_task_diagnostic_observation_v1(written[0], request=request, identity=identity) == result
    wrong_identity = {**identity, "diagnostic_ref": "d" * 32}
    with pytest.raises(ValueError, match="identity_invalid"):
        require_task_diagnostic_observation_v1(written[0], request=request, identity=wrong_identity)


def test_diagnostic_owner_round_trip_has_no_producer_identity() -> None:
    """新 owner 使用当前实际诊断标签，原完整 ID 和旧锚点不能混入恢复授权。"""
    request = _request()
    ref = "d" * 32
    labels = {
        "outbox_ref": request.outbox_ref,
        "operation_ref": request.operation_ref,
        "attempt_count": "1",
        "launcher_invocation_ref": request.operation_ref,
        "host_boot_id": fixtures._task().host_boot_id,
        "task_code": "kb-task-diagnostic",
        "original_task_code": OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH.value,
        "com.lyraflock-kb.authoritative-observer-ref": ref,
        **{
            key: "sha256:" + "a" * 64
            for key in (
                "candidate_lock_digest",
                "version_manifest_digest",
                "producer_artifact_digest",
                "producer_profile_digest",
                "diagnostic_request_digest",
            )
        },
    }
    owner = _records.TaskDiagnosticOwnerV1(
        ref,
        request.outbox_ref,
        request.operation_ref,
        1,
        request.operation_ref,
        fixtures._task().host_boot_id,
        123,
        200,
        "example.invalid/project@sha256:" + "a" * 64,
        labels,
        (("knowledge_backup", "172.28.244.5"),),
        20_027,
        20_027,
    )
    assert _records._parse_authoritative_observer_owner_v1(owner.canonical_bytes) == owner
    with pytest.raises(ValueError):
        replace(owner, observer_labels={**labels, "task_code": OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH.value})
    document = json.loads(owner.canonical_bytes)
    document["producer_container_id"] = "a" * 64
    with pytest.raises(ValueError, match="fields"):
        _records._parse_authoritative_observer_owner_v1(canonical_json_bytes_v1(document))


@pytest.mark.parametrize("task_type", [OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH, OutboxTaskTypeV1.QDRANT_CONTROL])
def test_diagnostic_scheduler_claims_then_observes_without_inventing_anchors(task_type: OutboxTaskTypeV1) -> None:
    """诊断只在原行领取后执行，未知态不重发，也不要求不存在的旧运行锚点。"""
    request = _request(task_type)
    payload = json.loads(request.payload_bytes)
    payload["reconciliation"] = {
        "claimed_at": request.database_claimed_at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "reconcile_only": True,
    }
    task = OutboxTaskV1(
        outbox_ref=request.outbox_ref,
        space_ref=fixtures._record().space_ref,
        operation_ref=request.operation_ref,
        task_type=task_type,
        payload=payload,
        payload_canonical_bytes=request.payload_bytes if task_type is OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH else None,
        payload_digest=(sha256(request.payload_bytes).digest()
                        if task_type is OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH else None),
        state=OutboxTaskStateV1.RUNNING,
        attempt_count=1,
        next_attempt_at=None,
        external_result_digest=None,
        created_at=request.database_claimed_at,
        completed_at=None,
    )
    repo = scheduling._Repository()
    repo.inspect_results[task.task_type] = [task]
    repo.reconcile_claims[task.task_type] = [task]

    expected_task = task

    class Diagnostic(scheduling._Runtime):
        async def bind_reconcile_candidate(
            self, candidate: OutboxTaskV1, *, preflight: OneShotTaskPreflightV1
        ) -> TaskDiagnosticPreflightV1:
            assert candidate is task and not preflight.runtime_anchors_bound
            return TaskDiagnosticPreflightV1(preflight, request)

        async def reconcile(
            self, task: OutboxTaskV1, *, preflight: OneShotTaskPreflightV1 | TaskDiagnosticPreflightV1
        ) -> OutboxTaskCompletionV1:
            assert isinstance(preflight, TaskDiagnosticPreflightV1)
            assert task is expected_task and not preflight.preflight.runtime_anchors_bound
            assert repo.claim_calls == [
                (OutboxClaimActionV1.INSPECT_RECONCILE_DUE, task.task_type),
                (OutboxClaimActionV1.RECONCILE_NEXT, task.task_type),
            ]
            assert repo.transaction_events[-1] == ("commit", task.task_type)
            self.reconcile_calls.append(task)
            return OutboxTaskCompletionV1.still_unknown()

    runtime = Diagnostic()
    asyncio.run(
        InternalControlScheduler(repo, runtime)._drain_reconcile(
            task.task_type, records=[], related=set(), deadline=float("inf")
        )
    )
    assert runtime.reconcile_calls == [task] and runtime.execute_calls == []
    assert repo.completions[0][1].terminal_state is OutboxTaskStateV1.RESULT_UNKNOWN


def _diagnostic_profile(
    task_type: OutboxTaskTypeV1 = OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH,
) -> OneShotProducerProfileV1:
    """从当前机器 owner 读取诊断能力，测试同一父 profile 的严格子树消费。"""
    candidate = json.loads((REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json").read_bytes())
    task_profile = candidate["fixed_policies"]["recovery"]["access_change_publish"]["task_profile"]
    if task_type is OutboxTaskTypeV1.QDRANT_CONTROL:
        task_profile = candidate["fixed_policies"]["deployment"]["operation_task_profiles"][task_type.value]
    return OneShotProducerProfileV1(
        task_type,
        "sha256:" + "a" * 64,
        "sha256:" + "b" * 64,
        task_profile["task_result_profile_id"],
        900,
        canonical_json_bytes_v1({"task_profile": task_profile}),
    )


@pytest.mark.parametrize("mutation", ["missing", "receipt_integer", "budget", "extra"])
def test_diagnostic_requires_exact_registered_capability(mutation: str) -> None:
    """机器能力必须完整相等，旧画像、整数假布尔或擅改预算都不能启用诊断。"""
    profile = _diagnostic_profile()
    engine_adapter._require_task_diagnostic_profile_v1(profile)
    locked = json.loads(profile.locked_profile_canonical_bytes)
    diagnostic = locked["task_profile"]["reconciliation_diagnostic"]
    if mutation == "missing":
        del locked["task_profile"]["reconciliation_diagnostic"]
    elif mutation == "receipt_integer":
        diagnostic["producer_receipt"] = 0
    elif mutation == "budget":
        diagnostic["maximum_runtime_seconds"] = 901
    else:
        diagnostic["arbitrary_path"] = "/tmp/other"
    with pytest.raises(LocalLauncherFailure, match="task_diagnostic_profile_invalid"):
        engine_adapter._require_task_diagnostic_profile_v1(
            replace(profile, locked_profile_canonical_bytes=canonical_json_bytes_v1(locked))
        )


@pytest.mark.parametrize("original_error", ["broker_reconcile_identity_missing", "broker_reconcile_identity_ambiguous"])
@pytest.mark.parametrize("task_type", [OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH, OutboxTaskTypeV1.QDRANT_CONTROL])
def test_broker_diagnostic_bind_only_follows_proved_missing_owner(
    monkeypatch: pytest.MonkeyPatch, original_error: str, task_type: OutboxTaskTypeV1,
) -> None:
    """同连接绑定只接管明确缺失分支，歧义保持原错且不执行任何远端观察。"""
    original = _request(task_type)
    profile = _diagnostic_profile(task_type)
    preflight = OneShotPreflightResultV1(
        dispatch_ticket="d" * 43,
        task_code=profile.task_type.value,
        dispatch_mode=OneShotDispatchModeV1.RECONCILE_ONLY,
        authenticated_peer_pid=123,
        next_sequence=2,
        producer_artifact_digest=profile.producer_artifact_digest,
        producer_profile_digest=profile.producer_profile_digest,
        task_result_profile_id=profile.task_result_profile_id,
        candidate_lock_digest="sha256:" + "c" * 64,
        version_manifest_digest="sha256:" + "d" * 64,
        profile_runtime_seconds=900,
        host_boot_id=None,
        preclaim_boottime_ns=None,
        profile_deadline_boottime_ns=None,
    )
    events: list[str] = []

    class Engine(engine_adapter.PosixDockerOneShotHostTaskEngineV1):
        def observe(self, query: OneShotHostObservationQueryV1) -> OneShotHostObservationResultV1:
            events.append("original-observe")
            raise LocalLauncherFailure(original_error)

        def require_task_producer_absent(self, spec: TaskDiagnosticSpecV1) -> None:
            assert spec.request == original
            events.append("host-absence")

        def diagnose_task(self, spec: TaskDiagnosticSpecV1) -> OneShotAuthoritativeObservationResultV1:
            pytest.fail("bind 必须在领取事务内保持本地只读")

    broker = object.__new__(broker_adapter.PosixInvocationScopedTaskBrokerV1)
    ticket = broker_adapter._BrokerTicketStateV1(preflight, profile, 30000000100)
    broker._tickets = {preflight.dispatch_ticket: ticket}
    broker._peer_pid = 123
    broker._boottime_ns = lambda: 100
    broker._launcher_invocation_ref = original.operation_ref
    broker._engine = object.__new__(Engine)
    monkeypatch.setattr(broker_adapter, "_read_broker_input_descriptor_v1", lambda _fd: original.canonical_bytes)
    request = OneShotBrokerRequestV1(
        original.operation_ref,
        2,
        OneShotBrokerActionV1.BIND_TASK_RECONCILE,
        {
            "outbox_ref": original.outbox_ref,
            "operation_ref": original.operation_ref,
            "attempt_count": original.attempt_count,
            "input_digest": original.input_digest,
            "dispatch_ticket": preflight.dispatch_ticket,
        },
    )
    if original_error == "broker_reconcile_identity_ambiguous":
        with pytest.raises(LocalLauncherFailure, match=original_error):
            broker._bind_task_reconcile_v1(request, 9)
        assert events == ["original-observe"] and ticket.task_diagnostic_request is None
    else:
        response, descriptor = broker._bind_task_reconcile_v1(request, 9)
        assert response == {"diagnostic_ready": True, "input_digest": original.input_digest}
        assert descriptor is None and ticket.task_diagnostic_request == original
        assert events == ["original-observe", "host-absence"]
        assert ticket.bound_container_id is None and ticket.preflight.host_boot_id is None
        with pytest.raises(LocalLauncherFailure, match="task_diagnostic_ticket_invalid"):
            broker._bind_task_reconcile_v1(request, 9)
        wrong = replace(
            request,
            sequence=3,
            action_code=OneShotBrokerActionV1.DIAGNOSE_TASK,
            arguments={**request.arguments, "input_digest": "sha256:" + "f" * 64},
        )
        with pytest.raises(LocalLauncherFailure, match="task_diagnostic_ticket_invalid"):
            broker._diagnose_task_v1(wrong)


@pytest.mark.skipif(os.name != "posix", reason="真实目录 FD 与 root owner 需要 Linux")
@pytest.mark.parametrize("owner", [(0, 0), (10033, 10100)])
@pytest.mark.requires_root
def test_diagnostic_result_directory_rebind_closes_original_fd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: tuple[int, int],
) -> None:
    """分别核对实际 UID/GID；结果目录同名换绑时拒绝，并关闭原目录句柄。"""
    if os.geteuid() != 0:
        pytest.skip("精确 root 目录身份需要真实 UID0")
    path = tmp_path / "result"
    path.mkdir(mode=0o700)
    os.chown(path, *owner)

    @contextmanager
    def fixture_parent(_path: Path, **_kwargs: object) -> Iterator[tuple[SimpleNamespace, str]]:
        descriptor = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            yield SimpleNamespace(descriptor=descriptor), path.name
        finally:
            os.close(descriptor)

    monkeypatch.setattr(engine_adapter, "open_trusted_root_parent_v1", fixture_parent)
    opened = None
    with (
        pytest.raises(OSError, match="diagnostic directory changed"),
        engine_adapter._open_task_diagnostic_directory_v1(
            path, owner_uid=owner[0], owner_gid=owner[1], deployment_paths=PRODUCTION_DEPLOYMENT_PATHS_V1
        ) as descriptor,
    ):
        opened = descriptor
        path.rename(tmp_path / "original-result")
        path.mkdir(mode=0o700)
    assert opened is not None
    with pytest.raises(OSError):
        os.fstat(opened)


@pytest.mark.skipif(os.name != "posix", reason="真实目录 FD 与 root owner 需要 Linux")
@pytest.mark.parametrize("state", ["absent", "container_present", "parent_rebound"])
@pytest.mark.requires_root
def test_diagnostic_original_absence_keeps_parent_fds_through_docker_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """全状态容器候选均阻断；读 Docker 期间原父目录换绑也不能形成无残留结论。"""
    if os.geteuid() != 0:
        pytest.skip("精确 root 目录身份需要真实 UID0")
    original = _request()
    engine = object.__new__(engine_adapter.PosixDockerOneShotHostTaskEngineV1)
    engine._deployment_paths = PRODUCTION_DEPLOYMENT_PATHS_V1
    engine._clock = lambda: original.database_claimed_at + timedelta(seconds=1201)
    engine._instances = {}
    engine._docker = Path("/usr/bin/docker")
    for field, leaf in (
        ("_task_input_root", "task-input"),
        ("_task_result_root", "task-result"),
        ("_task_secret_root", "secrets"),
        ("_task_state_root", "task-broker-state"),
    ):
        path = tmp_path / leaf
        path.mkdir(mode=0o700)
        setattr(engine, field, path)
    monkeypatch.setattr(
        engine, "_profile_resolver", SimpleNamespace(resolve=lambda _profile: SimpleNamespace()), raising=False,
    )
    monkeypatch.setattr(engine, "_preflight_resolved_v1", lambda *_args: None)
    monkeypatch.setattr(engine, "_producer_request_path_v1", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_task_files, "_verify_root_anchored_mount_source_v1", lambda *_args, **_kwargs: None)
    observed = []

    def docker_read(arguments: tuple[str, ...], _timeout: int, _check: bool) -> subprocess.CompletedProcess[str]:
        observed.append(arguments)
        assert arguments[1:4] == ("ps", "--all", "--no-trunc")
        assert arguments.count("--filter") == 1
        assert f"label=outbox_ref={original.outbox_ref}" in arguments
        if state == "parent_rebound":
            engine._task_input_root.rename(tmp_path / "retired-task-input")
            engine._task_input_root.mkdir(mode=0o700)
        return subprocess.CompletedProcess(arguments, 0, "a" * 64 if state == "container_present" else "", "")

    monkeypatch.setattr(engine, "_run", docker_read)
    spec = TaskDiagnosticSpecV1(_diagnostic_profile(), original, original.operation_ref)
    if state == "absent":
        engine.require_task_producer_absent(spec)
    else:
        with pytest.raises(LocalLauncherFailure, match="producer_present|runtime_root_changed"):
            engine.require_task_producer_absent(spec)
    assert len(observed) == 1
