"""原生维护只消费固定观察与清理能力，并绑定原安装与运行身份。"""

import io
import json
import os
import subprocess
import sys
from collections.abc import Buffer, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import asdict, replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_contracts.deployment.application_data import APPLICATION_STATE_FILE_NAMES, APPLICATION_STORAGE_GENERATION
from agent_contracts.deployment.native_application import (
    NativeApplicationProcessesV1,
    NativeApplicationProcessV1,
    NativeApplicationRuntimeBindingV1,
    NativeApplicationServiceV1,
)
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from app.application.conversation.knowledge_external_inventory import (
    ApplicationExternalDeletionObservationV1,
    ApplicationRuntimeServiceInventoryV1,
    ApplicationStagingInventoryV1,
)
from knowledge_base.adapters.execution import linux_task_engine as engine_module
from knowledge_base.adapters.execution import task_records, task_runtime_files
from knowledge_base.adapters.governance import application_maintenance_context as maintenance_context
from knowledge_base.adapters.governance import native_application_control as control
from knowledge_base.adapters.governance.application_binding import (
    BoundApplicationRuntimeV1,
    NativeApplicationStorageIdentityV1,
)
from knowledge_base.adapters.governance.application_maintenance_context import (
    ApplicationMaintenanceContextV1,
    application_producer_context_v1,
    require_application_producer_context_v1,
)
from knowledge_base.domain.execution.local_launcher import OneShotContainerLifecycleV1
from knowledge_base.domain.governance.governed_deletion import GovernedApplicationDeletionBindingV1
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
from scripts.operations import application_maintenance
from tests.unit.host_runtime.knowledge_base.execution import (
    _linux_task_engine_profile_resolution_test_support as recovery,
)
from tests.unit.host_runtime.knowledge_base.governance._application_deletion_result_test_support import _NOW, _task
from tests.unit.knowledge_base.execution import _producer_result_verification_test_support as fixtures

_DIGEST = "sha256:" + "a" * 64


def _binding() -> tuple[BoundApplicationRuntimeV1, NativeApplicationProcessesV1]:
    """纯身份夹具不宣称系统服务存在；实际 systemd 运行身份由 Linux 验收覆盖。"""
    installed = NativeApplicationRuntimeBindingV1(
        "01a07ab7-4ae4-799a-bec1-000000000702", APPLICATION_STORAGE_GENERATION, "storage_instance_fixture",
        "/srv/fixture/state", "/srv/fixture/uploads", "/etc/fixture/operation.lock", APPLICATION_STATE_FILE_NAMES,
        "/usr/local/libexec/fixture/maintain", _DIGEST, (("/etc/fixture/config.json", _DIGEST),),
        tuple(NativeApplicationServiceV1(role, role + ".service", "/etc/systemd/system/" + role + ".service",
                                         _DIGEST, uid, uid)
              for role, uid in (("backend", 1041), ("gateway", 1042))),
    )
    binding = BoundApplicationRuntimeV1(
        installed, NativeApplicationStorageIdentityV1(installed.storage_generation, installed.storage_instance),
        Path(installed.state_root), Path(installed.operation_lock_path), 1, 2, 1, 3, Path(installed.upload_root), 1, 4,
    )
    processes = NativeApplicationProcessesV1(binding.installation_digest, *(
        NativeApplicationProcessV1(service.service_code, service.unit_name, "a" * 32,
                                   installed.service_configuration_digest(service.service_code), "running", pid)
        for service, pid in zip(installed.services, (201, 202), strict=True)
    ))
    return binding, processes


def test_native_context_rejects_changed_storage_and_service_configuration() -> None:
    binding, original = _binding()
    original_context = json.loads(json.dumps(application_producer_context_v1(binding, original)))
    decoded = ApplicationMaintenanceContextV1.from_object(original_context)
    assert canonical_json_bytes_v1(decoded.to_object()) == canonical_json_bytes_v1(original_context)
    for field, key, value in (("application_storage_binding", "upload_inode", "900"),
                              ("application_service_binding", "backend", {
                                  **original_context["application_service_binding"]["backend"],
                                  "configuration_digest": "sha256:" + "b" * 64,
                              })):
        context = json.loads(json.dumps(application_producer_context_v1(binding, original)))
        context[field][key] = value
        with pytest.raises(ValueError):
            require_application_producer_context_v1(context, binding=binding)


@pytest.mark.parametrize(("status", "invocation", "accepted"), (
    ("running", "a" * 32, True), ("running", "b" * 32, False),
    ("exited", "a" * 32, True), ("exited", "b" * 32, False),
    ("exited", "", True), ("exited", "0" * 32, True),
))
def test_native_interruption_keeps_original_invocation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: str, invocation: str, accepted: bool,
) -> None:
    """中断对账拒绝同名服务的新启动；已退出且清空启动身份的服务仍按原任务对账。"""
    binding, processes = _binding()
    original = fixtures._task_input(_task())
    context = application_producer_context_v1(binding, processes)
    observed = replace(processes, gateway=replace(
        processes.gateway, status=status, invocation_id=invocation,
        process_id=processes.gateway.process_id if status == "running" else 0,
    ))

    def command(arguments: Sequence[str], _timeout: int, _check: bool) -> subprocess.CompletedProcess[str]:
        assert arguments[1] == "ps" and f"label=outbox_ref={original.outbox_ref}" in arguments
        return subprocess.CompletedProcess(arguments, 0, "c" * 64 + "\n", "")

    fixture = recovery._regular_recovery_fixture_v1(
        tmp_path, command_runner=command, publish_intent=True, publish_sidecar=True,
    )
    host = fixture.engine
    profile = replace(fixture.profile, task_type=OutboxTaskTypeV1.DELETION)
    host._instances[original.outbox_ref] = replace(
        fixture.instance, profile=profile, task_identity=task_records.EngineTaskIdentityV1.from_task_input(original),
    )
    monkeypatch.setattr(host, "_clock", lambda: original.database_claimed_at + timedelta(seconds=301))
    monkeypatch.setattr(host, "_boottime_ns", lambda: original.preclaim_boottime_ns + 301_000_000_000)
    monkeypatch.setattr(host, "load_verified_task_input", lambda _query: original)
    monkeypatch.setattr(host, "_require_application_task_lock_v1", lambda **_options: None)
    monkeypatch.setattr(host, "_require_producer_recovery_owner_v1", lambda *_args, **_options: None)
    monkeypatch.setattr(host, "_inspect_lifecycle_v1", lambda _cid: (
        OneShotContainerLifecycleV1.EXITED, None, None, 78,
    ))
    monkeypatch.setattr(engine_module, "_read_boot_id_v1", lambda _path: original.host_boot_id)
    monkeypatch.setattr(task_runtime_files, "_read_root_file_v1", lambda *_args, **_options: (
        canonical_json_bytes_v1(context)
    ))
    monkeypatch.setattr(engine_module, "open_application_runtime_binding_v1", lambda _paths: nullcontext(binding))
    monkeypatch.setattr(engine_module, "inspect_bound_application_v1", lambda *_args, **_options: observed)
    query = replace(
        fixture.query, profile=profile, outbox_ref=original.outbox_ref, attempt_count=original.attempt_count,
    )
    if not accepted:
        with pytest.raises(ValueError, match="native_application_runtime_changed"):
            host.observe_application_interruption(query)
    else:
        result = host.observe_application_interruption(query)
        assert result is not None and result["terminated_incomplete"] is True
        assert result["gateway_invocation_id"] == processes.gateway.invocation_id
        assert result["gateway_state"] == status


@pytest.mark.parametrize("observe", (False, True))
@pytest.mark.parametrize("envelope", ("valid", "missing", "non_mapping", "extra"))
def test_native_inventory_envelope_is_unwrapped_before_core_maintenance(
    monkeypatch: pytest.MonkeyPatch, observe: bool, envelope: str,
) -> None:
    """上层维护把原生库存交给核心的真实严格解析器；坏响应在任何核心调用前拒绝。"""
    binding, processes = _binding()
    task = fixtures._task_input(_task())
    governed = GovernedApplicationDeletionBindingV1.from_task_input(task)
    services = [
        ApplicationRuntimeServiceInventoryV1(
            process.service_code, process.service_unit, process.invocation_id, process.configuration_digest,
            _DIGEST, 0, 0, "running", process.process_id, "complete_registered_metadata_only",
        ) for process in (processes.backend, processes.gateway)
    ]
    observation = ApplicationExternalDeletionObservationV1(
        task.outbox_ref, task.input_digest, governed.obligation_ref, binding.installation_digest,
        task.host_boot_id, binding.generation.generation_ref, binding.generation.instance_ref,
        str(binding.volume_device), str(binding.volume_inode), services[0], services[1], _NOW,
        ApplicationStagingInventoryV1(
            root_device="1", root_inode="4", database_identity_digest=_DIGEST,
            governance_operation_ref=task.operation_ref, scope_digest=_DIGEST,
            relation_rewrite_inventory_digest=_DIGEST, physical_inventory_digest=_DIGEST,
            wal_retired_through="0" * 23 + "1", cleanup_revision=1, record_inventory_digest=_DIGEST,
            entry_inventory_digest=_DIGEST, remaining_matches=0, independent_read=True,
        ),
    )
    external = asdict(observation)
    external["observed_at"] = _NOW.isoformat(timespec="microseconds").replace("+00:00", "Z")
    responses: dict[str, Mapping[str, object]] = {
        "valid": {"observation": external}, "missing": {}, "non_mapping": {"observation": []},
        "extra": {"observation": external, "retained_logs": {}},
    }
    original_context = application_producer_context_v1(binding, processes)
    producer = {"independent_observation": True} if observe else None
    calls: list[str] = []
    core_result = {"observation": external, "core": {"completed": True}}

    def request(
        actual_binding: BoundApplicationRuntimeV1, action: str, *, payload: Mapping[str, object], seconds: int = 30,
    ) -> Mapping[str, object]:
        assert actual_binding is binding
        assert payload["task_input"] == json.loads(task.canonical_bytes)
        assert payload["original_processes"] == original_context["application_service_binding"]
        calls.append(action)
        if action == "inventory":
            return responses[envelope]
        assert action == ("observe-core" if observe else "purge-core") and seconds == 300
        assert payload["producer_result"] is producer
        # 与宿主核心维护使用同一解析器；整个响应信封不能伪装成实际库存。
        forwarded = payload["external_observation"]
        assert isinstance(forwarded, Mapping)
        assert ApplicationExternalDeletionObservationV1.from_object(forwarded) == observation
        return core_result

    real_read_text = Path.read_text

    def read_text(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
        if path == Path("/proc/sys/kernel/random/boot_id"):
            return task.host_boot_id
        return real_read_text(path, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(maintenance_context, "inspect_bound_application_v1", lambda *args, **kwargs: processes)
    monkeypatch.setattr(maintenance_context, "native_request_v1", request)
    def observe_inventory() -> Mapping[str, object]:
        return maintenance_context.observe_application_external_inventory_v1(
            task, binding=binding, original_context=original_context, deployment_paths=MagicMock(),
            docker=MagicMock(), observed_at=_NOW, producer_result=producer,
        )

    if envelope == "valid":
        assert observe_inventory() is core_result
        assert calls == ["inventory", "observe-core" if observe else "purge-core"]
    else:
        with pytest.raises(ValueError, match="^application_native_inventory_invalid$"):
            observe_inventory()
        assert calls == ["inventory"]


@pytest.mark.parametrize("action", ("start", "stop"))
def test_native_cleanup_has_no_service_lifecycle_capability(monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    """停启请求在调用宿主前拒绝，清理侧不能借固定助手操作整站生命周期。"""
    binding, _ = _binding()
    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: pytest.fail("不得派发停启命令"))
    with pytest.raises(ValueError, match="native_application_control_invalid"):
        control.native_request_v1(binding, action)


@pytest.mark.skipif(os.name != "posix", reason="原生宿主助手的非阻塞管道使用 POSIX selector")
@pytest.mark.parametrize(("kind", "padded_size"), (
    ("safe", 0), ("private", 0), ("duplicate", 0), ("safe", 65_536), ("safe", 65_537),
))
def test_native_helper_failure_only_forwards_safe_location(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], kind: str, padded_size: int,
) -> None:
    """实际助手失败只转发容量内的合法位置，正文、重复字段和超长内容均不输出。"""
    binding, _ = _binding()
    diagnostic = {"diagnostic": "runtime_failure_location", "causes": [
        {"exception_type": "PermissionError", "module": "native_maintenance.py", "function": "inventory_v1", "line": 20}
    ]}
    raw = json.dumps(diagnostic).encode()
    if kind == "private":
        raw = b"private material body"
    elif kind == "duplicate":
        raw = raw.replace(b'{"diagnostic":', b'{"diagnostic":"unregistered","diagnostic":', 1)
    code = ("import sys;sys.stdin.buffer.read();"
            f"sys.stderr.buffer.write({raw!r}.ljust({padded_size}, b' '));raise SystemExit(1)")
    with subprocess.Popen(
        (sys.executable, "-IBS", "-c", code),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as process:
        monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: process)
        with pytest.raises(ValueError, match="^native_application_control_failed$"):
            control.native_request_v1(binding, "inspect")
    stderr = capsys.readouterr().err
    assert (json.loads(stderr) == diagnostic) if kind == "safe" and padded_size <= 65_536 else stderr == ""


@pytest.mark.skipif(os.name != "posix", reason="原生宿主助手的非阻塞管道使用 POSIX selector")
def test_native_helper_accepts_exact_output_capacity(monkeypatch: pytest.MonkeyPatch) -> None:
    """恰好 4 MiB 的规范成功响应可用，输入仍携带同一安装摘要。"""
    binding, _ = _binding()
    code = ("import json,sys;request=json.loads(sys.stdin.buffer.read());"
            f"assert request['installation_digest']=={binding.installation_digest!r};"
            "sys.stdout.buffer.write(b'{\"data\":\"'+b'x'*(4194304-11)+b'\"}')")
    with subprocess.Popen(
        (sys.executable, "-IBS", "-c", code),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as process:
        monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: process)
        result = control.native_request_v1(binding, "inspect")
    assert result == {"data": "x" * (4_194_304 - 11)}


@pytest.mark.skipif(os.name != "posix", reason="原生宿主助手的非阻塞管道使用 POSIX selector")
@pytest.mark.parametrize("stream", ("stdout", "stderr"))
def test_native_helper_rejects_oversized_output_without_waiting_for_exit(
    monkeypatch: pytest.MonkeyPatch, stream: str,
) -> None:
    """有限输出超过容量后仍等待的助手须因容量拒绝，并在返回前回收。"""
    binding, _ = _binding()
    code = ("import sys,threading;sys.stdin.buffer.read();"
            f"sys.{stream}.buffer.write(b'x' * 4194305);sys.{stream}.buffer.flush();threading.Event().wait()")
    with subprocess.Popen(
        (sys.executable, "-IBS", "-c", code),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as process:
        monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: process)
        with pytest.raises(ValueError, match="^native_application_control_failed$") as caught:
            control.native_request_v1(binding, "inspect", seconds=2)
        assert isinstance(caught.value.__cause__, ValueError)
        assert str(caught.value.__cause__) == "host_query_output_limit"
        assert process.poll() is not None


@pytest.mark.parametrize("failure", (None, "operation", "write", "flush"))
def test_application_maintenance_receipt_output_failure_keeps_single_execution(
    failure: str | None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """固定维护入口仅执行一次；结果写入和刷新失败独立分类，不借真实 PG 或 root 验证输出。"""
    class Output(io.BytesIO):
        def write(self, value: Buffer) -> int:
            if failure == "write":
                raise OSError("synthetic private output failure")
            return super().write(value)

        def flush(self) -> None:
            if failure == "flush":
                raise BrokenPipeError("synthetic private output failure")

    request = {"installation_digest": _DIGEST, "seconds": 20, "payload": {}}
    receipt = {"core": {"completed": True}}
    operation = AsyncMock(
        return_value=receipt,
        side_effect=ValueError("synthetic private operation failure") if failure == "operation" else None,
    )
    output, diagnostics = Output(), io.StringIO()
    monkeypatch.setattr(application_maintenance, "os", SimpleNamespace(name="posix", geteuid=lambda: 0))
    monkeypatch.setattr(application_maintenance, "maintain_application", operation)
    monkeypatch.setattr(sys, "argv", ["fixed-maintenance", "purge-core"])
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(
        buffer=io.BytesIO(json.dumps(request).encode()),
    ))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=output, close=output.close))
    monkeypatch.setattr(sys, "stderr", diagnostics)
    binding = tmp_path / "binding"

    exit_code = application_maintenance.main(binding_file=binding)

    operation.assert_awaited_once_with(binding_file=binding, action="purge-core", request=request, raw_stream=None)
    if failure is None:
        assert exit_code == 0 and output.getvalue() == b'{"core":{"completed":true}}'
        assert diagnostics.getvalue() == ""
    elif failure == "operation":
        assert exit_code == 2 and output.getvalue() == b""
        assert json.loads(diagnostics.getvalue()) == {"error_code": "APPLICATION_POSTGRES_MAINTENANCE_FAILED"}
    else:
        assert exit_code == 3 and output.closed
        assert json.loads(diagnostics.getvalue()) == {
            "error_code": "APPLICATION_POSTGRES_MAINTENANCE_RESULT_EMISSION_FAILED",
        }
