"""原维护失败的实际 Docker 观察边界；不停止真实服务、不伪造物理清退成功。"""

import json
import subprocess
import time
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.execution import linux_task_engine as engine_module
from knowledge_base.adapters.execution import task_records as _records
from knowledge_base.adapters.execution import task_runtime_files as _task_files
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.adapters.governance.application_lifecycle import (
    inspect_bound_application_v1,
)
from knowledge_base.adapters.governance.application_maintenance_context import application_producer_context_v1
from knowledge_base.domain.execution.local_launcher import (
    LocalLauncherFailure,
    OneShotContainerLifecycleV1,
    OneShotDispatchModeV1,
    OneShotTaskInputV1,
)
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
from knowledge_base.ports.local_launcher import OneShotHostLaunchSpecV1, one_shot_server_labels_v1
from runtime_control.docker import PosixBoundedDockerExecutorV1
from tests.unit.host_runtime.knowledge_base.execution import (
    _linux_task_engine_profile_resolution_test_support as support,
)
from tests.unit.host_runtime.knowledge_base.execution._deployment_paths_test_support import isolated_paths
from tests.unit.host_runtime.knowledge_base.governance import _application_lifecycle_test_support as application
from tests.unit.host_runtime.knowledge_base.governance._application_maintenance_window_test_support import _input

__all__ = ["isolated_paths"]


@pytest.mark.parametrize(
    "condition",
    (
        "deadline",
        "absent_deadline",
        "absent_unverified",
        "utc_deadline_first",
        "boottime_deadline_first",
        "early_failure",
        "zero_exit",
        "writer_running",
        "extra_writer",
        "paused",
        "changed_config",
        "created_before_deadline",
        "created_deadline",
        "created_cleanup_unknown",
        "created_with_result",
        "created_wrong_dispatch",
        "created_state_changed",
        "created_extra_writer",
    ),
)
def test_interruption_observes_original_writers_and_mixed_application_states(
    tmp_path: Path,
    isolated_paths: DeploymentPathsV1,
    monkeypatch: pytest.MonkeyPatch,
    condition: str,
) -> None:
    """超时或原非零退出才能恢复；混合态保留实际状态，其他写者、暂停及配置变化一律拒绝。"""
    original = _input()
    binding = application._binding(isolated_paths)
    rows = json.loads(json.dumps(application._rows(binding, isolated_paths)))
    calls: list[tuple[str, ...]] = []
    container_id = "c" * 64
    removed: list[str] = []

    def command(arguments: Sequence[str], timeout: int, check: bool) -> subprocess.CompletedProcess[str]:
        assert timeout == 30 and check is False
        calls.append(tuple(arguments))
        if arguments[1] == "ps" and f"id={container_id}" in arguments:
            if condition == "absent_unverified":
                return subprocess.CompletedProcess(arguments, 1, "", "daemon unavailable")
            assert condition == "absent_deadline"
            output = ""
        elif arguments[1] == "ps" and any(value.startswith("label=outbox_ref=") for value in arguments):
            extra_writer = condition in {"extra_writer", "created_extra_writer"}
            output = ("" if condition in {"absent_deadline", "absent_unverified"}
                      or condition == "created_deadline" and removed
                      else container_id + "\n" + ("d" * 64 + "\n" if extra_writer else ""))
        elif arguments[1] == "ps":
            output = rows[0 if arguments[-3].endswith("=backend") else 1]["Id"] + "\n"
        else:
            assert arguments[1] == "inspect"
            if arguments[2] == container_id and condition in {"absent_deadline", "absent_unverified"}:
                return subprocess.CompletedProcess(arguments, 1, "", "No such object")
            output = json.dumps([next(row for row in rows if row["Id"] == arguments[2])])
        return subprocess.CompletedProcess(arguments, 0, output, "")

    docker = PosixBoundedDockerExecutorV1(docker_binary=Path("/usr/bin/docker"), command_runner=command)
    before = inspect_bound_application_v1(binding, deployment_paths=isolated_paths, docker=docker)
    context = application_producer_context_v1(binding, before)
    rows[1]["State"].update(Status="exited", Pid=0, Running=False)
    if condition == "absent_deadline":
        rows[0]["State"].update(Status="exited", Pid=0, Running=False)
    if condition == "paused":
        rows[0]["State"]["Paused"] = True
    if condition == "changed_config":
        rows[0]["Config"]["Labels"]["changed"] = "yes"
    fixture = support._regular_recovery_fixture_v1(
        tmp_path,
        command_runner=command,
        publish_intent=True,
        publish_sidecar=True,
    )
    host = fixture.engine
    profile = replace(fixture.profile, task_type=OutboxTaskTypeV1.DELETION)
    instance = replace(
        fixture.instance,
        profile=profile,
        task_identity=_records.EngineTaskIdentityV1.from_task_input(original),
    )
    host._instances[original.outbox_ref] = instance
    elapsed = (301 if condition in {
        "deadline", "absent_deadline", "absent_unverified", "utc_deadline_first",
            "created_deadline", "created_cleanup_unknown", "created_with_result",
            "created_wrong_dispatch", "created_state_changed", "created_extra_writer",
    } else 1)
    if condition == "boottime_deadline_first":
        elapsed = 299
    monkeypatch.setattr(host, "_deployment_paths", isolated_paths)
    monkeypatch.setattr(host, "_docker_executor", docker)
    monkeypatch.setattr(
        host, "_clock", lambda: original.database_claimed_at + timedelta(
            seconds=elapsed + (1 if condition == "created_deadline" and removed else 0)
        ),
    )
    boot_elapsed = 299 if condition == "utc_deadline_first" else elapsed
    if condition == "boottime_deadline_first":
        boot_elapsed = 300
    monkeypatch.setattr(
        host, "_boottime_ns", lambda: original.preclaim_boottime_ns
        + (boot_elapsed + (1 if condition == "created_deadline" and removed else 0)) * 1_000_000_000,
    )
    monkeypatch.setattr(host, "load_verified_task_input", lambda _query: original)
    monkeypatch.setattr(host, "_require_application_task_lock_v1", lambda **_options: None)
    owner_reads: list[bool] = []
    monkeypatch.setattr(
        host,
        "_require_producer_recovery_owner_v1",
        lambda _instance, **options: owner_reads.append(options["allow_absent"]),
    )
    lifecycle = (
        OneShotContainerLifecycleV1.RUNNING if condition == "writer_running"
        else OneShotContainerLifecycleV1.CREATED if condition.startswith("created_")
        else OneShotContainerLifecycleV1.EXITED
    )
    exit_code = 0 if condition in {"zero_exit", "utc_deadline_first", "boottime_deadline_first"} else 78
    if condition.startswith("created_") and condition != "created_with_result":
        (instance.result_directory / "result.json").unlink()
    inspections: list[str] = []

    def lifecycle_observation(_cid: str) -> tuple[OneShotContainerLifecycleV1, None, None, int | None]:
        inspections.append(_cid)
        if removed:
            return OneShotContainerLifecycleV1.ABSENT, None, None, None
        if condition == "created_state_changed" and len(inspections) > 1:
            return OneShotContainerLifecycleV1.RUNNING, None, None, exit_code
        return lifecycle, None, None, exit_code

    if condition not in {"absent_deadline", "absent_unverified"}:
        monkeypatch.setattr(
            host, "_inspect_lifecycle_v1", lifecycle_observation,
        )
    def remove_unstarted(full_id: str) -> bool:
        removed.append(full_id)
        return condition != "created_cleanup_unknown"

    monkeypatch.setattr(docker, "remove_unstarted_and_require_absent", remove_unstarted)
    monkeypatch.setattr(engine_module, "_read_boot_id_v1", lambda _path: original.host_boot_id)
    monkeypatch.setattr(_task_files, "_read_root_file_v1", lambda *_args, **_options: canonical_json_bytes_v1(context)
    )
    monkeypatch.setattr(engine_module, "open_application_runtime_binding_v1", lambda _paths: nullcontext(binding))
    query = replace(
        fixture.query, profile=profile, outbox_ref=original.outbox_ref, attempt_count=original.attempt_count
    )
    if condition == "created_wrong_dispatch":
        query = replace(query, dispatch_mode=OneShotDispatchModeV1.LAUNCH_ONCE)
    if condition in {
        "extra_writer", "paused", "changed_config", "created_cleanup_unknown", "created_with_result",
        "created_wrong_dispatch", "created_state_changed", "created_extra_writer",
    }:
        with pytest.raises((LocalLauncherFailure, ValueError)):
            host.observe_application_interruption(query)
    elif condition in {"zero_exit", "writer_running", "absent_unverified", "created_before_deadline"}:
        assert host.observe_application_interruption(query) is None
    else:
        result = host.observe_application_interruption(query)
        assert result is not None
        assert result["backend_state"] == ("exited" if condition == "absent_deadline" else "running")
        assert result["gateway_state"] == "exited"
        assert result["termination_kind"] == (
            "deadline_exhausted"
            if condition in {
                "deadline", "absent_deadline", "utc_deadline_first", "boottime_deadline_first", "created_deadline",
            }
            else "producer_failed"
        )
        if condition == "absent_deadline":
            assert result["producer_container_id"] == container_id
            assert result["producer_exit_code"] is None
        if condition == "created_deadline":
            assert result["elapsed_boottime_ns"] == str(302 * 1_000_000_000)
            assert result["observed_at"] == (
                original.database_claimed_at + timedelta(seconds=302)
            ).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        assert len(owner_reads) == (3 if condition == "created_deadline" else 2)
        assert all(owner_reads) if condition != "created_deadline" else owner_reads == [True, False, True]
    assert removed == ([container_id] if condition in {"created_deadline", "created_cleanup_unknown"} else [])
    assert all(call[1] in {"inspect", "ps"} for call in calls)


@pytest.mark.parametrize("fault", ("start_unknown", "absence_unverified"))
def test_created_application_instance_remains_supervised_after_partial_launch_failure(
    tmp_path: Path,
    isolated_paths: DeploymentPathsV1,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    """已创建原 CID 在 stop/start 失败后仍受原截止监督；未证明不存在则保留全部恢复材料。"""
    original = _input()
    binding = application._binding(isolated_paths)
    container_id = "c" * 64
    rows = json.loads(json.dumps(application._rows(binding, isolated_paths)))
    elapsed = [1]
    calls: list[tuple[str, ...]] = []

    def command(arguments: Sequence[str], timeout: int, check: bool) -> subprocess.CompletedProcess[str]:
        assert 1 <= timeout <= 30
        calls.append(tuple(arguments))
        action = arguments[1]
        if action == "create":
            output = container_id
        elif action == "ps":
            output = rows[0 if arguments[-3].endswith("=backend") else 1]["Id"] + "\n"
        elif action == "inspect":
            output = json.dumps([next(row for row in rows if row["Id"] == arguments[2])])
        else:
            assert action == "start" and arguments[2] == container_id
            return subprocess.CompletedProcess(arguments, 1, "", "original start response unknown")
        return subprocess.CompletedProcess(arguments, 0, output, "")

    fixture = support._regular_recovery_fixture_v1(
        tmp_path,
        command_runner=command,
        publish_intent=True,
        publish_sidecar=True,
    )
    host = fixture.engine
    docker = PosixBoundedDockerExecutorV1(docker_binary=Path("/usr/bin/docker"), command_runner=command)
    profile = replace(fixture.profile, task_type=OutboxTaskTypeV1.DELETION)
    resolved = replace(
        fixture.resolved,
        uid=10001,
        gid=10001,
        deletion_leaf="application",
        allowed_action_codes=frozenset(),
        network_addresses=(),
        read_only_mounts=(),
        read_write_mounts=(),
    )

    class Inspection:
        """已完成同行锁候选核验的边界替身；只准原密封输入进入 launch。"""

        def require_task_input(self, supplied: OneShotTaskInputV1) -> None:
            assert supplied.canonical_bytes == original.canonical_bytes

    monkeypatch.setattr(host, "_application_claim_inspection", Inspection())
    monkeypatch.setattr(host, "_deployment_paths", isolated_paths)
    monkeypatch.setattr(host, "_clock", lambda: original.database_claimed_at + timedelta(seconds=elapsed[0]))
    monkeypatch.setattr(host, "_boottime_ns", lambda: original.preclaim_boottime_ns + elapsed[0] * 1_000_000_000)
    monkeypatch.setattr(engine_module, "_read_boot_id_v1", lambda _path: original.host_boot_id)
    monkeypatch.setattr(host, "_resolve_task_profile_v1", lambda _profile, _input: resolved)
    monkeypatch.setattr(host, "_application_execution_docker_v1", lambda _input: docker)
    monkeypatch.setattr(host, "_preflight_resolved_v1", lambda *_args: None)
    monkeypatch.setattr(host, "_require_application_task_lock_v1", lambda **_options: None)
    monkeypatch.setattr(host, "_require_producer_runtime_absent_v1", lambda *_args, **_options: None)
    monkeypatch.setattr(engine_module, "open_application_runtime_binding_v1", lambda _paths: nullcontext(binding))
    monkeypatch.setattr(host, "_write_recovery_record_v1", lambda *_args, **_options: None)
    monkeypatch.setattr(
        host,
        "_write_task_input_file_v1",
        lambda _input: (fixture.instance.input_path, fixture.instance.input_directory),
    )
    monkeypatch.setattr(
        host, "_write_producer_context_file_v1", lambda *_args, **_options: fixture.instance.producer_context_path
    )
    monkeypatch.setattr(host, "_create_producer_result_directory_v1", lambda *_args: fixture.instance.result_directory)
    monkeypatch.setattr(host, "_write_registered_request_file_v1", lambda *_args: None)
    monkeypatch.setattr(host, "_copy_consumed_secret_files_v1", lambda *_args: ())
    monkeypatch.setattr(host, "_create_produced_secret_directory_v1", lambda *_args: None)
    monkeypatch.setattr(_task_files, "_write_create_new_v1", lambda *_args, **_options: None)
    monkeypatch.setattr(_task_files, "_verify_root_anchored_mount_source_v1", lambda *_args, **_options: None)
    monkeypatch.setattr(engine_module, "_require_result_mount_v1", lambda *_args, **_options: None)
    monkeypatch.setattr(docker, "require_image_volume_targets_covered", lambda _spec: None)
    monkeypatch.setattr(host, "_publish_producer_create_intent_v1", lambda _ref: None)
    monkeypatch.setattr(host, "_publish_producer_container_id_v1", lambda *_args: None)
    monkeypatch.setattr(host, "_connect_secondary_networks_v1", lambda *_args: None)
    monkeypatch.setattr(host, "_verify_created_v1", lambda *_args, **_options: None)
    monkeypatch.setattr(host, "_require_producer_recovery_owner_v1", lambda *_args, **_options: None)
    monkeypatch.setattr(engine_module, "observe_application_external_inventory_v1", lambda *_args, **_options: {})
    monkeypatch.setattr(engine_module, "_fill_root_empty_runtime_file_v1", lambda *_args, **_options: None)
    spec = OneShotHostLaunchSpecV1(
        profile,
        original,
        support._INVOCATION_REF,
        "A" * 43,
        one_shot_server_labels_v1(original, profile=profile, launcher_invocation_ref=support._INVOCATION_REF),
    )
    before = {
        path: path.read_bytes() for path in (fixture.owner_path, fixture.sidecar_path, fixture.instance.input_path)
    }
    with pytest.raises(LocalLauncherFailure, match="launch_result_unknown") as failure:
        host.launch(spec)
    assert host._instances[original.outbox_ref].container_id == container_id
    assert all(row["State"]["Status"] == "running" for row in rows), (repr(failure.value.__cause__), calls)
    assert not any(call[1] == "stop" for call in calls)
    elapsed[0] = 1
    waits: list[float] = []

    def advance_original_window(seconds: float) -> None:
        waits.append(seconds)
        elapsed[0] = 301

    monkeypatch.setattr(time, "sleep", advance_original_window)
    monkeypatch.setattr(host, "_application_instance_input_v1", lambda _instance: original)
    monkeypatch.setattr(
        host,
        "_inspect_lifecycle_v1",
        lambda *_args, **_options: (OneShotContainerLifecycleV1.CREATED, None, None, None),
    )
    removals: list[str] = []

    def remove(full_id: str) -> bool:
        removals.append(full_id)
        return fault != "absence_unverified"

    monkeypatch.setattr(host, "_remove_container_and_require_absent_v1", remove)
    if fault == "absence_unverified":
        with pytest.raises(LocalLauncherFailure, match="cleanup_failed"):
            host._supervise_owned_instances_v1()
        assert original.outbox_ref in host._instances
    else:
        host._supervise_owned_instances_v1()
        assert original.outbox_ref not in host._instances
    assert removals == [container_id]
    assert waits == [1]
    assert all(path.read_bytes() == value for path, value in before.items())
