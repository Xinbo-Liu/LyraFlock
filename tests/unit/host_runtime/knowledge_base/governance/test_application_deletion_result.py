"""任务擦除与应用、知识控制面的独立证明；保持原来源、时间和义务身份。"""

import asyncio
import io
import json
import os
import time
from collections.abc import Mapping
from dataclasses import asdict, fields, replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from typing import TypedDict
from unittest.mock import AsyncMock

import pytest
from pydantic import TypeAdapter

from agent_contracts.deployment.application_data import APPLICATION_STATE_FILE_NAMES, APPLICATION_STORAGE_GENERATION
from agent_contracts.deployment.native_application import NativeApplicationRuntimeBindingV1, NativeApplicationServiceV1
from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.knowledge.maintenance import ApplicationPostgresDeletionResultV1
from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from agent_contracts.tasks.sources import TaskSourceBinding
from app.application.conversation.knowledge_external_inventory import (
    ApplicationExternalDeletionObservationV1,
    ApplicationRuntimeServiceInventoryV1,
    ApplicationStagingInventoryV1,
)
from app.application.tasks.models import TaskState, TaskStep
from app.infrastructure.postgres import PostgresTransaction
from app.infrastructure.task_store.knowledge_maintenance import affected_task_refs, verify_knowledge_tasks
from app.infrastructure.task_store.rows import outcome_payload, round_payload, step_payload, task_payload
from knowledge_base.application.control.producer_result_verification import (
    ProducerResultVerificationError,
    verify_producer_result_record_v1,
)
from knowledge_base.domain.execution.one_shot_observation import task_result_field_names_digest_v1
from knowledge_base.domain.execution.task_observation import AuthoritativeTaskObservationV1
from knowledge_base.domain.governance.governed_deletion import GovernedApplicationDeletionBindingV1
from knowledge_base.domain.governance.outbox import OutboxTaskStateV1, OutboxTaskV1
from knowledge_base.ports.application_maintenance import (
    ApplicationMaintenanceInputV1,
    ApplicationMaintenanceRunnerPortV1,
)
from knowledge_base.workers import deletion_once, one_shot_files
from tests.integration.tasks import support as task_support
from tests.unit.host_runtime.knowledge_base.governance._application_deletion_result_test_support import (
    _NOW,
    _binding,
    _result,
    _task,
)
from tests.unit.knowledge_base.execution import _producer_result_verification_test_support as fixtures


class _Observation:
    """只替代独立 IO 的返回值，完整结果记录、字段、摘要及任务校验都调用生产实现。"""

    def __init__(self, task: OutboxTaskV1, result: Mapping[str, object]) -> None:
        self.task, self.result = task, result

    def read_authoritative_observation(
        self, *, task: OutboxTaskV1, task_result_profile_id: str, result_field_names: tuple[str, ...],
    ) -> AuthoritativeTaskObservationV1:
        assert task is self.task and task_result_profile_id == "deletion"
        assert result_field_names == tuple(sorted(self.result))
        return AuthoritativeTaskObservationV1(
            outbox_ref=task.outbox_ref, operation_ref=task.operation_ref, task_code=task.task_type.value,
            task_result_profile_id=task_result_profile_id, result_fields=self.result, verified_persistence_bytes=None,
        )


@pytest.mark.parametrize("object_kind", ("material", "source"))
def test_access_change_binding_matches_actual_object_across_core_and_application(object_kind: str) -> None:
    """原操作保持独立身份，来源收紧覆盖所有版本；材料收紧仍只影响原材料。"""
    source, material = fixtures._WRITER_CREDENTIAL_REF, fixtures._ATTEMPT_REF
    binding = replace(
        _binding(), change_object_kind=object_kind, change_object_ref=source if object_kind == "source" else material,
    )
    values = asdict(binding)
    values.pop("schema_version")
    governed = GovernedApplicationDeletionBindingV1(**values)
    assert governed.change_object_kind == object_kind and governed.change_object_ref == binding.change_object_ref
    for version in (fixtures._SPACE_REF, fixtures._OUTBOX_REF):
        assert binding.affects_material(
            space_ref=binding.space_ref, source_ref=source, source_version_ref=version, material_ref=material,
        )
    assert binding.affects_material(
        space_ref=binding.space_ref, source_ref=source, source_version_ref=fixtures._OUTBOX_REF,
        material_ref=fixtures._OUTBOX_REF,
    ) is (object_kind == "source")
    assert not binding.affects_material(
        space_ref=fixtures._OUTBOX_REF, source_ref=source,
        source_version_ref=fixtures._SPACE_REF, material_ref=material,
    )
    for original in (binding, governed):
        with pytest.raises(KnowledgeContractError):
            replace(original, trigger_object_ref=fixtures._OUTBOX_REF, target_ref=fixtures._OUTBOX_REF)
        with pytest.raises(KnowledgeContractError):
            replace(original, change_object_kind="space")


@pytest.mark.parametrize("case", [
    "bindings", "outcome", "step", "missing_version", "null_version", "unknown_materials", "boolean_revision",
    "missing_result", "null_result",
])
def test_task_erasure_checks_original_persisted_facts(case: str) -> None:
    """完整空值与未知材料保持原义；来源遗漏、转型或重复字段不能改写擦除判定。"""
    version_case = case in {"missing_version", "null_version", "unknown_materials", "boolean_revision"}
    binding = replace(_binding(), change_object_kind="source", change_object_ref=fixtures._WRITER_CREDENTIAL_REF)
    source = task_support.source_binding(binding.change_object_ref, space_ref=binding.space_ref,
        material_refs=(fixtures._ATTEMPT_REF,) if version_case and case != "unknown_materials" else None,
        access_revision=1 if version_case and case != "unknown_materials" else None,
        knowledge_version_ref=fixtures._OUTBOX_REF if case in {"missing_version", "boolean_revision"} else None)
    if version_case:
        binding = replace(binding, trigger_object_kind="knowledge_version", trigger_object_ref=fixtures._OUTBOX_REF,
            target_ref=fixtures._OUTBOX_REF, effect_kind="version_delete_accepted",
            effect_ref=binding.governance_operation_ref,
            change_object_kind="knowledge_version", change_object_ref=fixtures._OUTBOX_REF)
    run = task_support._run().model_copy(update={"state": TaskState.REVOKED,
        "metadata": {"revocation_operation_ref": binding.governance_operation_ref}})
    payload = json.loads(task_payload(run))
    for field in ("result", "question", "question_options", "user_inputs", "runtime_state"):
        payload.pop(field)
    row = {"task_ref": run.task_ref, "owner_source": run.owner.source, "owner_namespace": run.owner.namespace,
        "principal_id": run.owner.principal_id, "request_key": run.request_key, "input_digest": run.input_digest,
        "state": run.state.value, "revision": run.revision, "current_round": run.round.number,
        "claim_ref": None, "lease_expires_at": None, "payload_json": dumps_canonical_json(payload),
        "round_json": round_payload(run.round)}
    document = TypeAdapter(TaskSourceBinding).dump_python(source, mode="json")
    binding_json = dumps_canonical_json(document)
    binding_row = {"bindings": "[" + binding_json + "]", "round_number": 1, "recorded_round": 1,
        "kind": "tool", "state": "completed", "result_type": "string", "error_type": "null",
        "error_code": None, "step_valid": True, "result_valid": True}
    outcome = {"outcome_json": outcome_payload(run), "round_number": 1}
    step = TaskStep(task_ref=run.task_ref, round_number=1, sequence=1, step_ref="step_erased", kind="tool",
        state="completed", created_at=run.created_at, updated_at=run.updated_at,
        input_json="{}", result_json=None, error_code="revoked")
    step_row = {"step_json": step_payload(step), "task_ref": run.task_ref, "round_number": 1,
        "sequence": 1, "step_ref": step.step_ref}
    connection = AsyncMock(spec=PostgresTransaction)
    connection.in_transaction = True
    connection.fetch_one.return_value = {**row, "payload_json": task_payload(run)}

    async def read() -> tuple[str, ...]:
        """只替代查询返回行，候选、完整恢复及擦除判定仍调用实际产品入口。"""
        if case in {"bindings", "missing_result", "null_result"} or version_case:
            connection.fetch_all.side_effect = [[row], [binding_row]]
            return await affected_task_refs(connection, binding)
        connection.fetch_all.side_effect = [[row], [], [{"task_ref": run.task_ref}], [outcome], [step_row]]
        return tuple(await verify_knowledge_tasks(connection, binding))

    assert asyncio.run(read()) == (() if case == "null_version" else (run.task_ref,))
    if case == "bindings":
        binding_row["bindings"] = "[" + binding_json[:-1] + ',"source_versions":[["other_source","version"]]}]'
    elif case in {"missing_result", "null_result"}:
        binding_row.update(bindings=None, result_type=None if case == "missing_result" else "null", result_valid=None)
    elif case == "outcome":
        raw = outcome["outcome_json"]
        assert isinstance(raw, str)
        outcome["outcome_json"] = raw.replace('"question":null', '"question":"synthetic_body"')
        with pytest.raises(ValueError, match="任务治理历史轮次仍有正文"):
            asyncio.run(read())
        outcome["outcome_json"] = raw.replace('"question":null', '"question":"synthetic_body","question":null')
    elif case == "step":
        raw = step_row["step_json"]
        assert isinstance(raw, str)
        body = dumps_canonical_json(dumps_canonical_json({"body": "synthetic_body"}))
        step_row["step_json"] = raw.replace('"input_json":"{}"', '"input_json":' + body)
        with pytest.raises(ValueError, match="任务治理步骤仍有正文"):
            asyncio.run(read())
        step_row["step_json"] = raw.replace('"input_json":"{}"', '"input_json":' + body + ',"input_json":"{}"')
    elif case in {"missing_version", "boolean_revision"}:
        if case == "missing_version":
            document.pop("knowledge_version_ref")
        else:
            document["access_revision"] = True
        binding_row["bindings"] = dumps_canonical_json([document])
    else:
        connection.execute.assert_not_awaited()
        return
    reason = "task_source_bindings_invalid" if version_case else "task_snapshot_invalid"
    with pytest.raises(RuntimeError, match=reason):
        asyncio.run(read())
    connection.execute.assert_not_awaited()


def test_version_application_binding_keeps_original_delete_identity() -> None:
    """版本删除不能冒充访问变更、缓存义务或另一原操作；应用与控制面采用同一绑定。"""
    binding = replace(
        _binding(), trigger_object_kind="knowledge_version", trigger_object_ref=fixtures._SPACE_REF,
        target_ref=fixtures._SPACE_REF, effect_kind="version_delete_accepted", effect_ref=fixtures._OPERATION_REF,
        change_object_kind="knowledge_version", change_object_ref=fixtures._SPACE_REF,
    )
    fields_value = asdict(binding)
    fields_value.pop("schema_version")
    governed = GovernedApplicationDeletionBindingV1(**fields_value)
    assert governed.effect_ref == binding.governance_operation_ref
    assert not binding.affects_material(
        space_ref=binding.space_ref, source_ref=fixtures._SPACE_REF,
        source_version_ref=fixtures._SPACE_REF, material_ref=fixtures._SPACE_REF,
    )
    class DeletionFieldChanges(TypedDict, total=False):
        effect_kind: str
        effect_ref: str
        target_kind: str
        change_object_ref: str
        trigger_object_kind: str

    cases: tuple[DeletionFieldChanges, ...] = (
        {"effect_kind": "committed_access_change"}, {"effect_ref": fixtures._ATTEMPT_REF},
        {"target_kind": "cache"}, {"change_object_ref": fixtures._ATTEMPT_REF},
        {"trigger_object_kind": "source_lineage"},
    )
    for changes in cases:
        with pytest.raises(KnowledgeContractError):
            replace(binding, **changes)
        with pytest.raises(KnowledgeContractError):
            replace(governed, **changes)


def _verify(
    producer: Mapping[str, object], observed: Mapping[str, object], *,
    started_offset: float = 1.5, completed_offset: float = 1.75,
) -> Mapping[str, object]:
    """调用正式结果记录校验入口，返回可提交的独立删除观察结果。"""
    task = _task()
    envelope = json.loads(fixtures._producer_result_record(task, producer))
    envelope["task_result_profile_id"] = "deletion"
    envelope["started_at"] = (_NOW + timedelta(seconds=started_offset)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    envelope["completed_at"] = (_NOW + timedelta(seconds=completed_offset)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    envelope["record_digest"] = "sha256:" + sha256(canonical_json_bytes_v1({
        key: value for key, value in envelope.items() if key != "record_digest"
    })).hexdigest()
    result = verify_producer_result_record_v1(
        producer_exit_code=0,
        producer_result_bytes=canonical_json_bytes_v1(envelope), task=task,
        task_input=fixtures._task_input(task), version_baseline=fixtures._BASELINE,
        producer_artifact_digest=fixtures._PRODUCER_DIGEST, observation_port=_Observation(task, observed),
    )
    assert result.terminal_state is OutboxTaskStateV1.SUCCEEDED
    return result.verified_result_object()


def test_independent_application_result_keeps_fresh_time_and_original_app_binding() -> None:
    """结果经应用绑定和完整记录校验；结束时刻不同时仍采用独立观察的 PostgreSQL 证明字段。"""
    producer, observed = _result(), _result(offset=2)
    producer.verify_for(_binding(), _NOW + timedelta(hours=1))
    assert ApplicationPostgresDeletionResultV1.from_object(producer.to_object()) == producer
    assert observed.result_digest != producer.result_digest
    assert _verify(producer.to_object(), observed.to_object()) == observed.to_object()


@pytest.mark.parametrize("host_offset,started_offset,completed_offset,accepted", (
    (1, 1.5, 1.75, True),
    (0, 0, 0, True),
    (-1, 1.5, 1.75, False),
    (1, 0.5, 1.75, False),
    (1, 1.5, 1.25, False),
))
def test_application_result_requires_claim_host_cleanup_then_worker_verification(
    host_offset: int, started_offset: float, completed_offset: float, accepted: bool,
) -> None:
    """原领取、宿主清理和工作器核验必须依次发生，允许同一时刻边界但拒绝倒序。"""
    producer, observed = _result(offset=host_offset).to_object(), _result(offset=2).to_object()
    if accepted:
        assert _verify(producer, observed, started_offset=started_offset,
                       completed_offset=completed_offset) == observed
    else:
        with pytest.raises(ProducerResultVerificationError, match="producer_result_time_invalid"):
            _verify(producer, observed, started_offset=started_offset, completed_offset=completed_offset)


@pytest.mark.parametrize("defect", (
    "different_database", "different_inventory", "different_obligation", "before_producer", "deadline",
    "original_window", "original_revision",
    "bad_digest", "boolean_count", "noncanonical_time",
))
def test_independent_application_result_rejects_unproven_identity_or_observation(defect: str) -> None:
    """独立摘要、原义务与修订、严格数值和原截止不能被第二条记录绕过。"""
    changes: dict[str, object] = {}
    if defect in {"different_database", "different_inventory"}:
        field = "application_database_identity_digest"
        if defect == "different_inventory":
            field = "external_record_inventory_digest"
        changes[field] = fixtures._sha("8")
    elif defect == "different_obligation":
        changes["deletion_obligation_ref"] = fixtures._WRITER_CREDENTIAL_REF
    elif defect == "original_revision":
        changes["cleanup_revision"] = _binding().effect_revision - 1
    producer = _result(changes=changes if defect == "original_revision" else None)
    observed = _result(
        offset={"before_producer": 0, "deadline": 3600, "original_window": 300}.get(defect, 2), changes=changes,
    ).to_object()
    if defect == "bad_digest":
        observed["result_digest"] = fixtures._sha("0")
    elif defect == "boolean_count":
        observed["cleanup_revision"] = False
    elif defect == "noncanonical_time":
        observed["completed_at"] = "2026-08-30T01:00:02Z"
    with pytest.raises(ProducerResultVerificationError):
        _verify(producer.to_object(), observed)


@pytest.mark.parametrize("observation_only", (False, True))
@pytest.mark.parametrize("executor_available", (False, True))
def test_application_worker_requires_injected_executor_and_preserves_bound_result(
    monkeypatch: pytest.MonkeyPatch, observation_only: bool, executor_available: bool,
) -> None:
    """应用分支仅调用组合根能力；无能力拒绝，有能力时保留原任务、观察模式和完整结果。"""
    task = fixtures._task_input(_task())
    result = _result().to_object()
    field_names = tuple(sorted(field.name for field in fields(ApplicationPostgresDeletionResultV1)))
    installation = {"runtime_kind": "compose", "test_boundary": "original installation"}
    storage = {"test_boundary": "original storage"}
    containers = {"test_boundary": "original containers"}
    external = {"test_boundary": "host observation"}
    context = {
        "schema_version": 1, "producer_artifact_digest": fixtures._sha("a"),
        "producer_profile_digest": fixtures._sha("b"), "task_result_profile_id": "deletion",
        "application_runtime_binding": installation, "application_storage_binding": storage,
        "application_container_binding": containers,
    }
    files = {
        one_shot_files.ONE_SHOT_INPUT_PATH_V1: task.canonical_bytes,
        one_shot_files.ONE_SHOT_PRODUCER_CONTEXT_PATH_V1: canonical_json_bytes_v1(context),
        Path("/run/lyraflock-kb/application-host-observation.json"): canonical_json_bytes_v1(external),
    }
    if observation_only:
        identity = {
            "outbox_ref": task.outbox_ref, "operation_ref": task.operation_ref,
            "attempt_count": task.attempt_count, "task_code": task.task_code,
            "task_input_digest": task.input_digest, "producer_profile_digest": context["producer_profile_digest"],
            "task_result_profile_id": "deletion",
            "result_field_names_digest": task_result_field_names_digest_v1(field_names),
        }
        files[one_shot_files.ONE_SHOT_OBSERVATION_REQUEST_PATH_V1] = canonical_json_bytes_v1({
            "schema_version": 1, "broker_identity": identity, "result_field_names": list(field_names),
        })
        files[Path("/run/lyraflock-kb/application-producer-result.json")] = canonical_json_bytes_v1(result)

    def read(path: Path, _limit: int) -> bytes:
        if path not in files:
            raise FileNotFoundError(path)
        return files[path]

    calls: list[bytes | None] = []

    def maintenance(request: ApplicationMaintenanceInputV1) -> ApplicationPostgresDeletionResultV1:
        assert request.task == task
        assert not isinstance(request.external_observation, bytes)
        assert request.external_observation.read() == canonical_json_bytes_v1(external)
        assert request.producer_context == canonical_json_bytes_v1(context)
        calls.append(request.producer_result)
        return _result()

    published: list[tuple[str, bytes]] = []
    worker_times = iter(("2026-08-30T01:00:01.500000Z", "2026-08-30T01:00:01.750000Z"))
    monkeypatch.setattr(one_shot_files, "worker_utc_now_v1", lambda: next(worker_times))
    monkeypatch.setattr(deletion_once, "read_fixed_worker_file_v1", read)
    monkeypatch.setattr(deletion_once, "open_fixed_worker_file_v1", lambda path, limit: io.BytesIO(read(path, limit)))
    monkeypatch.setattr(one_shot_files, "write_fixed_worker_record_v1",
                        lambda raw, *, observation: published.append((
                            "authoritative-observation.json" if observation else "result.json", raw)))
    if not executor_available:
        assert deletion_once.main() == 78
        assert calls == []
        if observation_only:
            assert published == []
        else:
            assert len(published) == 1
            document = json.loads(published[0][1])
            assert document["outcome"] == "failed"
            assert document["input_digest"] == task.input_digest
            assert document["result"] == {
                "phase": "execution", "failure_code": "worker_execution_failed", "attempt_count": task.attempt_count,
            }
        return
    assert deletion_once.main(application_maintenance=maintenance) == 0
    assert calls == [canonical_json_bytes_v1(result) if observation_only else None]
    assert len(published) == 1
    name, raw = published[0]
    assert name == ("authoritative-observation.json" if observation_only else "result.json")
    document = json.loads(raw)
    assert document["result_fields" if observation_only else "result"] == result
    assert document["outbox_ref"] == task.outbox_ref and document["operation_ref"] == task.operation_ref
    assert document["task_input_digest" if observation_only else "input_digest"] == task.input_digest
    assert document["record_digest"] == "sha256:" + sha256(canonical_json_bytes_v1({
        key: value for key, value in document.items() if key != "record_digest"
    })).hexdigest()
    if not observation_only:
        original_task = _task()
        verified = verify_producer_result_record_v1(
            producer_exit_code=0, producer_result_bytes=raw, task=original_task, task_input=task,
            version_baseline=fixtures._BASELINE, producer_artifact_digest=fixtures._PRODUCER_DIGEST,
            observation_port=_Observation(original_task, _result(offset=2).to_object()),
        )
        assert verified.terminal_state is OutboxTaskStateV1.SUCCEEDED


def test_application_composition_injects_same_executor_and_keeps_worker_exit_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """生产组合入口只注入现有维护实现，失败退出码由唯一工作器原样返回。"""
    from app.composition import knowledge_maintenance

    def worker_main(*, application_maintenance: ApplicationMaintenanceRunnerPortV1 | None = None) -> int:
        assert application_maintenance is knowledge_maintenance.run_application_knowledge_deletion_v1
        return 78

    monkeypatch.setattr(deletion_once, "main", worker_main)
    assert knowledge_maintenance.main() == 78


def test_native_deletion_verifies_mounted_state_and_original_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """工作器核对原生进程身份并读取固定容器挂载目标，不访问宿主状态路径。"""
    from app.composition import knowledge_maintenance
    from knowledge_base.domain.governance.governed_deletion import GovernedApplicationDeletionBindingV1

    task = fixtures._task_input(_task())
    governed = GovernedApplicationDeletionBindingV1.from_task_input(task)
    native = NativeApplicationRuntimeBindingV1(
        fixtures._OUTBOX_REF, APPLICATION_STORAGE_GENERATION, "storage_instance_fixture",
        "/srv/unmounted-native-state", "/srv/unmounted-native-uploads", "/etc/native-operation.lock",
        APPLICATION_STATE_FILE_NAMES, "/usr/local/libexec/native-maintain", fixtures._sha("a"),
        (("/etc/native-installation.json", fixtures._sha("b")),),
        tuple(NativeApplicationServiceV1(
            code, f"{code}.service", f"/etc/systemd/system/{code}.service", fixtures._sha("c"), uid, gid,
        ) for code, uid, gid in (("backend", 1041, 2041), ("gateway", 1042, 2042))),
    )
    mounted = tmp_path / "mounted-state"
    mounted.mkdir()
    lock = tmp_path / "operation.lock"
    lock.write_bytes(b"")
    volume_stat, lock_stat = mounted.stat(), lock.stat()
    services = {
        service.service_code: ApplicationRuntimeServiceInventoryV1(
            service.service_code, service.unit_name, "a" * 32,
            native.service_configuration_digest(service.service_code), fixtures._sha("d"), 0, 0,
            "running", 10001, "complete_registered_metadata_only",
        ) for service in native.services
    }
    observation = ApplicationExternalDeletionObservationV1(
        task.outbox_ref, task.input_digest, governed.obligation_ref,
        "sha256:" + sha256(native.canonical_bytes()).hexdigest(), task.host_boot_id,
        native.storage_generation, native.storage_instance, str(volume_stat.st_dev), str(volume_stat.st_ino),
        services["backend"], services["gateway"], _NOW + timedelta(milliseconds=500),
        ApplicationStagingInventoryV1(root_device="1", root_inode="2", database_identity_digest=fixtures._sha("e"),
            governance_operation_ref=governed.governance_operation_ref, scope_digest=fixtures._sha("a"),
            relation_rewrite_inventory_digest=fixtures._sha("b"), physical_inventory_digest=fixtures._sha("c"),
            wal_retired_through="0" * 23 + "1", cleanup_revision=1, record_inventory_digest=fixtures._sha("d"),
            entry_inventory_digest=fixtures._sha("f"), remaining_matches=0, independent_read=True),
    )
    external = asdict(observation)
    external["observed_at"] = observation.observed_at.isoformat(timespec="microseconds").replace("+00:00", "Z")
    process_binding = {
        code: {"service_code": code, "service_unit": value.service_unit,
               "invocation_id": value.invocation_id, "configuration_digest": value.configuration_digest}
        for code, value in services.items()
    }
    storage_binding = {
        "generation_ref": native.storage_generation, "instance_ref": native.storage_instance,
        "volume_device": str(volume_stat.st_dev), "volume_inode": str(volume_stat.st_ino),
        "operation_lock_device": str(lock_stat.st_dev), "operation_lock_inode": str(lock_stat.st_ino),
        "upload_device": "1", "upload_inode": "2",
    }
    class _Clock:
        @staticmethod
        def now(_zone: object) -> object:
            return _NOW + timedelta(seconds=1)

    original_read_text = Path.read_text
    def read_text(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
        if path == Path("/proc/sys/kernel/random/boot_id"):
            return task.host_boot_id
        return original_read_text(path, encoding=encoding, errors=errors)

    monkeypatch.setattr(knowledge_maintenance, "CONTAINER_APPLICATION_ROOT", tmp_path)
    monkeypatch.setattr(knowledge_maintenance, "LOCAL_STATE_PATH", "mounted-state")
    monkeypatch.setattr(knowledge_maintenance, "OPERATION_LOCK_RUNTIME_TARGET", str(lock))
    monkeypatch.setattr(knowledge_maintenance, "datetime", _Clock)
    monkeypatch.setattr(os, "geteuid", lambda: 1041, raising=False)
    monkeypatch.setattr(time, "CLOCK_BOOTTIME", 7, raising=False)
    monkeypatch.setattr(time, "clock_gettime_ns", lambda _clock: 2_000_000_000, raising=False)
    monkeypatch.setattr(Path, "read_text", read_text)

    context = canonical_json_bytes_v1({
        "application_runtime_binding": native.to_object(), "application_storage_binding": storage_binding,
        "application_service_binding": process_binding,
    })
    result = knowledge_maintenance.run_application_knowledge_deletion_v1(ApplicationMaintenanceInputV1(
        task, context, canonical_json_bytes_v1({"observation": external, "core": _result().to_object()}),
    ))
    assert result == _result()
    with pytest.raises(KnowledgeContractError, match="application_native_observation_invalid"):
        knowledge_maintenance.run_application_knowledge_deletion_v1(ApplicationMaintenanceInputV1(
            task, context, canonical_json_bytes_v1({"observation": external}),
        ))
    external["backend"]["invocation_id"] = "b" * 32
    with pytest.raises(KnowledgeContractError, match="application_maintenance_original_process_changed"):
        knowledge_maintenance.run_application_knowledge_deletion_v1(ApplicationMaintenanceInputV1(
            task, context, canonical_json_bytes_v1({"observation": external, "core": _result().to_object()}),
        ))
