"""验证 Docker one-shot 引擎每次入口只解析一次冻结 profile。"""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Never, cast

import pytest

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_BUILD_STAGING_ROOT_PATH,
    KNOWLEDGE_QDRANT_TASK_ROOT_PATH,
    KNOWLEDGE_REQUEST_TARGET_PATH,
    KNOWLEDGE_RUNTIME_DIRECTORY_PATHS_V1,
)
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.evaluation.host_execution import (
    EvaluationContainerObservationV1,
    PosixEvaluationExecutionV1,
)
from knowledge_base.adapters.execution import content_task_broker_process as broker_process_adapter
from knowledge_base.adapters.execution import linux_task_engine as task_engine_adapter
from knowledge_base.adapters.execution import one_shot_docker_drivers as docker_drivers
from knowledge_base.adapters.execution import task_profiles as _profiles
from knowledge_base.adapters.execution import task_records as _records
from knowledge_base.adapters.execution import task_runtime_files as _task_files
from knowledge_base.adapters.execution.linux_task_engine import (
    PosixDockerOneShotHostTaskEngineV1,
)
from knowledge_base.adapters.execution.storage_capacity import PosixHostDataStorageCapacityV1
from knowledge_base.adapters.query.tokenizer_runtime_binding import (
    tokenizer_runtime_binding_bytes_v1,
)
from knowledge_base.domain.build.build_broker import (
    ImportBuildOperationKindV1,
    ImportBuildWorkerInputV1,
    ImportPackageIdentityContextBindingV1,
    KnowledgeBuildIdentityContextBindingV1,
)
from knowledge_base.domain.execution.local_launcher import (
    LocalLauncherFailure,
    OneShotContainerLifecycleV1,
    OneShotDirectTaskTypeV1,
    OneShotDispatchModeV1,
    OneShotProducerResultStateV1,
    OneShotTaskInputV1,
)
from knowledge_base.domain.execution.storage_capacity import StorageCapacitySnapshotV1
from knowledge_base.domain.foundation.cas_space import canonical_space_cas_leaf_v1
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
from knowledge_base.domain.import_processing.document_processing_runtime import (
    DocumentProcessingArtifactIdentityV1,
    parse_document_processing_runtime_binding_v1,
)
from knowledge_base.evaluation.ending import EvaluationExecutionReceiptV1
from knowledge_base.ports.local_launcher import (
    DIRECT_ONE_SHOT_SERVER_LABEL_FIELDS_V1,
    ONE_SHOT_SERVER_LABEL_FIELDS_V1,
    OneShotDirectHostLaunchSpecV1,
    OneShotHostLaunchSpecV1,
    OneShotHostObservationQueryV1,
    OneShotProducerProfileV1,
    direct_one_shot_server_labels_v1,
    one_shot_server_labels_v1,
)
from runtime_control.container_identity import is_full_docker_container_id_v1
from runtime_control.docker import (
    DockerContainerLifecycleV1,
    DockerNetworkPlanV1,
)
from tests.repository_test_support import REPOSITORY_ROOT
from tests.unit.host_runtime.knowledge_base.execution._linux_task_engine_profile_resolution_test_support import (
    _ATTEMPT_REF,
    _DIGEST_A,
    _DIGEST_B,
    _IMAGE_REFERENCE,
    _INVOCATION_REF,
    _OPERATION_REF,
    _OUTBOX_REF,
    _QDRANT_CONTROL_NETWORK,
    _SPACE_LEAF,
    _SPACE_REF,
    _TOKENIZER_BINDING,
    _VERSION_BASELINE,
    _emulate_bound_parent_io,
    _hardened_temporary_tmpfs_v1,
    _profile_v1,
    _regular_recovery_fixture_v1,
    _regular_task_input_v1,
    _resolved_profile_v1,
)
from tests.unit.knowledge_base._storage_capacity_test_support import MutableStorageCapacityV1

_PACKAGE_REF = "018f0a12-345b-7abc-8123-456789abcdef"
_VERSION_REF = "018f0a12-345c-7abc-8123-456789abcdef"
_CREDENTIAL_REF = "018f0a12-345e-7abc-8123-456789abcdef"
_CREATE_TASK_REF = "018f0a12-345f-7abc-8123-456789abcdef"
_CREDENTIAL_TASK_REF = "018f0a12-3460-7abc-8123-456789abcdef"


@pytest.mark.parametrize("failure", (
    ValueError("native_application_configuration_changed"),
    OSError("binding unreadable"),
))
def test_deletion_profile_reports_application_installation_drift(
    monkeypatch: pytest.MonkeyPatch, failure: Exception,
) -> None:
    """应用安装失效不能伪装为三叶冻结配置损坏，也不能放松另外两叶。"""
    from knowledge_base.adapters.execution.linux_launcher_proofs import CandidateLockedOneShotProducerRegistryV1

    candidate = json.loads((REPOSITORY_ROOT
                            / "docs/knowledge_base/contract/candidate-lock.json").read_bytes())
    registry = CandidateLockedOneShotProducerRegistryV1()
    monkeypatch.setattr(type(registry._candidate_cache), "load", lambda _self, _baseline: candidate)  # noqa: SLF001
    profile = registry.resolve(OutboxTaskTypeV1.DELETION, baseline=_VERSION_BASELINE)
    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF, version_baseline=_VERSION_BASELINE,
        project_image_reference=_IMAGE_REFERENCE, project_image_manifest_digest=_DIGEST_A,
    )

    assert engine._profile_resolver.resolve(profile, deletion_leaf="local").deletion_leaf == "local"  # noqa: SLF001
    assert engine._profile_resolver.resolve(profile, deletion_leaf="postgres").deletion_leaf == "postgres"  # noqa: SLF001

    def invalid_binding() -> tuple[int, int]:
        raise failure

    monkeypatch.setattr(engine, "_application_identity_v1", invalid_binding)
    with pytest.raises(LocalLauncherFailure, match="^task_application_binding_invalid$"):
        engine._profile_resolver.resolve(profile, deletion_leaf="application")  # noqa: SLF001


@pytest.mark.parametrize("lifecycle", (OneShotContainerLifecycleV1.CREATED, OneShotContainerLifecycleV1.EXITED))
def test_finished_evaluation_failure_keeps_original_recovery_when_receipt_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lifecycle: OneShotContainerLifecycleV1,
) -> None:
    """准备失败须立即返回且保留原恢复文件；不得继续等待完整预算或伪造容器退出。"""
    def unexpected_docker(*_args: object) -> Never:
        raise AssertionError("failed preparation must not start another Docker wait")

    fixture = _regular_recovery_fixture_v1(tmp_path, command_runner=unexpected_docker,
                                         publish_intent=True, publish_sidecar=True)
    profile = replace(fixture.profile, task_type=OutboxTaskTypeV1.RELEASE_EVALUATION)
    finished = threading.Event()
    finished.set()
    # 故障注入替身：只替代已退出监督线程的状态；恢复身份、查询验证和失败传播使用正式引擎。
    supervisor = cast(PosixEvaluationExecutionV1, SimpleNamespace(
        finished=finished, failure_code="evaluation_execution_requires_reconciliation"))
    instance = replace(fixture.instance, profile=profile, evaluation=supervisor)
    fixture.engine._instances[_OUTBOX_REF] = instance  # noqa: SLF001
    (instance.result_directory / "result.json").unlink()
    preserved = {p: p.read_bytes() for p in (fixture.owner_path, fixture.intent_path, fixture.sidecar_path)}
    monkeypatch.setattr(fixture.engine, "_inspect_lifecycle_v1",
                        lambda *_args: (lifecycle, None, None, None))

    def recovery(_instance: object, _query: object) -> Never:
        raise LocalLauncherFailure("evaluation_unstarted_run_conflict")

    # 未获得独立收尾证据时保留未知状态；不等待 created 容器，也不补造成功结果。
    monkeypatch.setattr(fixture.engine, "_finish_unstarted_evaluation_v1", recovery)
    monkeypatch.setattr(fixture.engine, "_recover_exited_evaluation_v1", recovery)
    with pytest.raises(LocalLauncherFailure, match="evaluation_unstarted_run_conflict"):
        fixture.engine.observe(replace(fixture.query, profile=profile))
    assert {p: p.read_bytes() for p in preserved} == preserved


@pytest.mark.parametrize("case", ("retired", "same_launcher", "parent_alive", "parent_unreadable",
                                  "supervisor_active", "supervisor_failed"))
def test_receipt_recovery_requires_original_host_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    """存活或未知原监督者不能与回执恢复并行；失败线程必须实际关闭。"""
    fixture = _regular_recovery_fixture_v1(tmp_path, command_runner=lambda *_args: pytest.fail("unexpected Docker"),
                                         publish_intent=True, publish_sidecar=True)
    if case != "same_launcher":
        fixture.engine._launcher_invocation_ref = _PACKAGE_REF
    closed: list[bool] = []
    if case.startswith("supervisor"):
        finished = threading.Event()
        if case == "supervisor_failed":
            finished.set()
        # 故障注入替身：只提供退休证明需要的结束事件、失败状态及关闭观察，避免启动真实生产者。
        supervisor = cast(PosixEvaluationExecutionV1, SimpleNamespace(finished=finished,
            failure_code="evaluation_execution_requires_reconciliation", close=lambda: closed.append(True)))
        fixture = replace(fixture, instance=replace(fixture.instance, evaluation=supervisor))
    monkeypatch.setattr(fixture.engine, "_run", lambda args, *_rest: subprocess.CompletedProcess(
        args, 1 if case == "parent_unreadable" else 0, "parent" if case == "parent_alive" else "", ""))
    if case in {"retired", "supervisor_failed"}:
        fixture.engine._require_evaluation_host_retired_v1(fixture.instance, fixture.query)
        assert closed == ([True] if case == "supervisor_failed" else [])
    else:
        with pytest.raises(LocalLauncherFailure, match="evaluation_original_host_not_retired"):
            fixture.engine._require_evaluation_host_retired_v1(fixture.instance, fixture.query)
        assert not closed


@pytest.mark.parametrize(
    "case", ("clean", "cleanup_failure", "still_present", "changed_exit", "postgres_cleanup_failure"),
)
def test_recovered_receipt_is_published_only_after_cleanup_and_repeated_exit_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    """凭据或数据库清理失败、缺席未确认及退出变化均禁止发布回执。"""
    from knowledge_base.adapters.evaluation import postgres_lifecycle

    fixture = _regular_recovery_fixture_v1(tmp_path, command_runner=lambda *_args: pytest.fail("unexpected Docker"),
                                         publish_intent=True, publish_sidecar=True)
    started = datetime(2026, 9, 2, tzinfo=UTC)
    receipt = EvaluationExecutionReceiptV1(run_ref=_OUTBOX_REF, target_identity_digest=_DIGEST_A,
        definition_digest=_DIGEST_A, dataset_identity_digest=_DIGEST_A, policy_digest=_DIGEST_A,
        result_kind="completed", producer_exit_code=0, cleanup_status="clean", environment_profile="isolated_test",
        started_at=started, finished_at=started + timedelta(seconds=2), resources=None,
        failure_stage=None, failure_code=None)
    metadata = {"run_ref": _OUTBOX_REF, "target_identity_digest": _DIGEST_A, "definition_digest": _DIGEST_A,
        "policy_digest": _DIGEST_A, "execution_finished_at": (started + timedelta(seconds=1)).isoformat(),
        "failure_code": None, "resources": None}
    events: list[str] = []

    def observed(*_arguments: object) -> EvaluationContainerObservationV1:
        events.append("inspect")
        return EvaluationContainerObservationV1(started, receipt.finished_at,
            1 if case == "changed_exit" and events.count("inspect") > 1 else 0, False)

    def cleanup(directory: Path, **_keywords: object) -> None:
        assert directory == fixture.secret_root / _OUTBOX_REF
        events.append("cleanup")
        if case == "cleanup_failure":
            raise LocalLauncherFailure("broker_cleanup_failed")
        if case == "still_present":
            directory.mkdir()

    def finish_postgres(paths: object, container_id: str) -> None:
        """模拟外部暂存库维护入口，核对原实例并记录数据库清理顺序。"""
        assert paths is fixture.engine._deployment_paths and container_id == fixture.instance.container_id
        events.append("postgres_cleanup")
        if case == "postgres_cleanup_failure":
            raise LocalLauncherFailure("evaluation_postgres_cleanup_failed")

    monkeypatch.setattr(postgres_lifecycle, "finish_interrupted_evaluation_postgres", finish_postgres)
    monkeypatch.setattr(task_engine_adapter, "read_evaluation_container_observation_v1", observed)
    monkeypatch.setattr(task_engine_adapter, "_cleanup_secret_directory_v1", cleanup)
    monkeypatch.setattr(fixture.engine, "_resolve_task_profile_v1", lambda *_args: fixture.resolved)
    monkeypatch.setattr(fixture.engine, "_publish_evaluation_execution_v1", lambda *_args: events.append("publish"))
    if case == "clean":
        fixture.engine._complete_recovered_evaluation_v1(
            fixture.instance, fixture.task_input, {"metadata": metadata}, receipt)
        assert events == ["inspect", "cleanup", "inspect", "postgres_cleanup", "publish"]
    else:
        with pytest.raises((LocalLauncherFailure, ValueError)):
            fixture.engine._complete_recovered_evaluation_v1(
                fixture.instance, fixture.task_input, {"metadata": metadata}, receipt)
        assert "publish" not in events


@pytest.mark.skipif(os.name != "posix" or getattr(os, "geteuid", lambda: -1)() != 0,
                    reason="真实凭据交付要求 Linux root 文件身份")
@pytest.mark.parametrize("case", ("token", "required-empty", "wrong-mode", "missing"))
@pytest.mark.requires_root
def test_registered_secret_delivery_requires_content_and_private_identity(
    case: str,
) -> None:
    """真实临时文件通过正式复制入口；必需内容及私密身份缺失时拒绝并回收暂存。"""
    candidate = json.loads((REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json").read_bytes())
    secret_id = "qdrant_read_only_api_key"
    entry = candidate["fixed_policies"]["secret_files"]["entries"][secret_id]
    with tempfile.TemporaryDirectory(prefix="lyraflock-kb-secret-test-", dir="/run") as temporary:
        root = Path(temporary)
        static, staged = root / "static", root / "staged"
        static.mkdir(mode=0o700)
        staged.mkdir(mode=0o700)
        source = static / secret_id
        raw = b"synthetic-token" if case == "token" else b""
        if case != "missing":
            source.write_bytes(raw)
            source.chmod(0o600 if case == "wrong-mode" else 0o400)
        secret = _profiles.ResolvedSecretFileV1(  # noqa: SLF001
            secret_id, entry["storage_class"], str(source), entry["container_path"], entry["format_code"], None,
        )
        resolved = replace(_resolved_profile_v1(), uid=10030, gid=10100,
                           secret_ids=(secret_id,), consumed_secret_profiles=(secret,))
        engine = PosixDockerOneShotHostTaskEngineV1(
            launcher_invocation_ref=_INVOCATION_REF, version_baseline=_VERSION_BASELINE,
            project_image_reference=_IMAGE_REFERENCE, project_image_manifest_digest=_DIGEST_A,
            static_secret_root=static, task_secret_root=staged,
        )
        if case in {"required-empty", "wrong-mode", "missing"}:
            with pytest.raises(OSError):
                engine._copy_consumed_secret_files_v1(_regular_task_input_v1(), resolved)  # noqa: SLF001
            assert list(staged.iterdir()) == []
        else:
            copied = engine._copy_consumed_secret_files_v1(_regular_task_input_v1(), resolved)  # noqa: SLF001
            assert len(copied) == 1 and copied[0].read_bytes() == raw
            info = copied[0].stat()
            assert (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (10030, 10100, 0o400)


@pytest.fixture(autouse=True)
def _available_storage(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """宿主生命周期用例隔离容量与目录句柄前提，独立验证资源和恢复顺序。"""

    monkeypatch.setattr(
        PosixHostDataStorageCapacityV1,
        "observe_capacity",
        lambda _self: MutableStorageCapacityV1().snapshot,
    )
    if os.name != "posix":
        monkeypatch.setattr(task_engine_adapter, "_require_result_directory_v1", _portable_result_directory_v1)
        parents = _emulate_bound_parent_io(tmp_path_factory.getbasetemp(), monkeypatch)
        monkeypatch.setattr(
            _task_files, "_open_runtime_cleanup_parent_v1", lambda path, **_options: parents.open_host_parent(path),
        )
        monkeypatch.setattr(_task_files, "_fsync_directory_path_v1", lambda _path: None)


def _portable_result_directory_v1(
    directory: Path, *, result_name: str | None, missing_ok: bool = False, **_ownership: object,
) -> None:
    """编排测试仅替代 POSIX 文件身份检查；未知成员和链接仍拒绝。"""
    if not directory.exists() and missing_ok:
        return
    expected = {directory / result_name} if result_name is not None else set()
    if any(path not in expected or path.is_symlink() or not path.is_file() for path in directory.iterdir()):
        raise OSError("unknown result runtime member")


def _document_processing_artifacts_v1() -> DocumentProcessingArtifactIdentityV1:
    """构造 launcher 已接受的项目镜像与 Docling 制品事实。"""

    return DocumentProcessingArtifactIdentityV1(
        project_binding_record_digest=_DIGEST_A,
        project_image_manifest_digest=_DIGEST_A,
        parser_binding_record_digest=_DIGEST_B,
        parser_image_manifest_digest=_DIGEST_B,
        parser_policy_digest=_DIGEST_A,
    )


def _portable_mkdir_exact_v1(path: Path, mode: int, *, allow_existing: bool = False, **_deployment: object) -> None:
    """在非 POSIX CI 仅替代 UID/GID 复核，保留 create-new/existing 语义。"""

    try:
        path.mkdir(mode=mode, parents=False, exist_ok=allow_existing)
    except FileExistsError:
        raise LocalLauncherFailure("broker_runtime_path_exists") from None


def _portable_write_create_new_v1(path: Path, payload: bytes, _mode: int, **_deployment: object) -> None:
    """编排测试保留 O_EXCL create-new；root 目录身份与 O_TMPFILE 由原子发布专项独立验证。"""

    descriptor = path.open("xb")
    try:
        descriptor.write(payload)
    finally:
        descriptor.close()


def _install_portable_direct_recovery_io_v1(
    monkeypatch: pytest.MonkeyPatch,
    writer: Callable[[Path, bytes, int], None],
) -> None:
    """为编排测试替换 root-only 发布与持锁读取，保留 create-new 和 owner 生命周期。"""

    def publish_owner(path: Path, payload: bytes, **_deployment: object) -> _task_files.OwnedFileDescriptorV1:  # noqa: SLF001
        writer(path, payload, 0o400)
        return _task_files.OwnedFileDescriptorV1(os.open(os.devnull, os.O_RDONLY))  # noqa: SLF001

    def open_owner(path: Path, **_deployment: object) -> tuple[bytes, _task_files.OwnedFileDescriptorV1, bool]:  # noqa: SLF001
        return (
            path.read_bytes(),
            _task_files.OwnedFileDescriptorV1(os.open(os.devnull, os.O_RDONLY)),  # noqa: SLF001
            True,
        )

    def require_bound_container_id(path: Path, container_id: str, **_deployment: object) -> None:
        expected = (container_id + "\n").encode("ascii")
        if not is_full_docker_container_id_v1(container_id) or path.read_bytes() != expected:
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")

    monkeypatch.setattr(_task_files, "_publish_locked_direct_recovery_record_v1", publish_owner)
    monkeypatch.setattr(_task_files, "_publish_create_new_v1",
        lambda path, payload, mode, **_deployment: writer(path, payload, mode),
    )
    monkeypatch.setattr(_task_files, "_open_direct_recovery_record_v1", open_owner)
    monkeypatch.setattr(
        PosixDockerOneShotHostTaskEngineV1,
        "_require_bound_direct_recovery_container_id_v1",
        staticmethod(require_bound_container_id),
    )


class _BrokerProcessProbe:
    """用事件序列模拟 launcher 已创建的唯一 broker 子进程。"""

    def __init__(
        self,
        *,
        runtime_root: Path,
        operation_ref: str,
        events: list[str],
        ack_failure: LocalLauncherFailure | None = None,
        close_failure: bool = False,
        is_running_failure: bool = False,
    ) -> None:
        self.pid = 4242
        self.operation_directory = runtime_root / operation_ref
        self.events = events
        self.ack_failure = ack_failure
        self.close_failure = close_failure
        self.is_running_failure = is_running_failure
        self.running = True

    def require_task_input(self, task_input: ImportBuildWorkerInputV1) -> None:
        assert task_input.operation_kind is ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING
        assert task_input.authority_binding.operation_ref == self.operation_directory.name

    def wait_until_ready(self) -> None:
        self.events.append("broker-ready")

    def acknowledge_parent(self, *, container_id: str, image_manifest_digest: str) -> None:
        assert container_id == "c" * 64
        assert image_manifest_digest == _DIGEST_A
        self.events.append("broker-ack")
        if self.ack_failure is not None:
            raise self.ack_failure

    def is_running(self) -> bool:
        if self.is_running_failure:
            raise LocalLauncherFailure("broker-observation-failed")
        return self.running

    def close_and_reap(self) -> int:
        self.events.append("broker-close-reap")
        self.running = False
        if self.close_failure:
            self.close_failure = False
            raise LocalLauncherFailure("content_task_broker_cleanup_failed")
        return 0


class _BrokerProcessFactoryProbe:
    """只接受类型化父工作，不向测试暴露 argv/env/path 自由输入。"""

    def __init__(
        self,
        *,
        events: list[str] | None = None,
        runtime_root: Path = Path("/run/lyraflock-kb/content-task-broker"),
        ack_failure: LocalLauncherFailure | None = None,
    ) -> None:
        self.runtime_root = runtime_root
        self.events = [] if events is None else events
        self.ack_failure = ack_failure
        self.handle: _BrokerProcessProbe | None = None

    def start(self, task_input: ImportBuildWorkerInputV1) -> _BrokerProcessProbe:
        assert task_input.operation_kind is ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING
        self.events.append("broker-seal-spawn")
        self.handle = _BrokerProcessProbe(
            runtime_root=self.runtime_root,
            operation_ref=task_input.authority_binding.operation_ref,
            events=self.events,
            ack_failure=self.ack_failure,
        )
        return self.handle


def _direct_task_input_v1(
    operation_kind: ImportBuildOperationKindV1,
) -> ImportBuildWorkerInputV1:
    """构造两类直接父工作共用的已绑定输入。"""

    binding: ImportPackageIdentityContextBindingV1 | KnowledgeBuildIdentityContextBindingV1
    if operation_kind is ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING:
        binding = ImportPackageIdentityContextBindingV1(
            operation_ref=_OPERATION_REF,
            space_ref=_SPACE_REF,
            manifest_digest=_DIGEST_A,
        )
        operation_deadline = 691_200_000_000_100
    else:
        binding = KnowledgeBuildIdentityContextBindingV1(
            operation_ref=_OPERATION_REF,
            space_ref=_SPACE_REF,
            knowledge_version_ref=_VERSION_REF,
            attempt_ref=_ATTEMPT_REF,
            source_snapshot_ref=_DIGEST_A,
            build_input_digest=_DIGEST_B,
            built_access_revision=7,
            collection_ref="kb_" + _SPACE_REF.replace("-", "") + "_" + _ATTEMPT_REF.replace("-", ""),
            writer_credential_ref=_CREDENTIAL_REF,
            credential_expires_at=datetime(2026, 9, 2, tzinfo=UTC),
            qdrant_setup_tasks={
                "build_collection_create": _CREATE_TASK_REF,
                "writer_credential_issue": _CREDENTIAL_TASK_REF,
            },
        )
        operation_deadline = 72_000_000_000_100
    return ImportBuildWorkerInputV1(
        launcher_invocation_ref=_INVOCATION_REF,
        task_code=OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER,
        candidate_lock_digest=_DIGEST_A,
        version_manifest_digest=_DIGEST_B,
        host_boot_id="12345678-1234-4234-8234-123456789abc",
        preclaim_boottime_ns=100,
        profile_deadline_boottime_ns=691_500_000_000_100,
        operation_deadline_boottime_ns=operation_deadline,
        operation_kind=operation_kind,
        authority_binding=binding,
    )


def _direct_profile_v1(*, task_profile: object | None = None) -> OneShotProducerProfileV1:
    """构造 direct worker 的已锁定 profile。"""

    return OneShotProducerProfileV1(
        task_type=OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER,
        producer_artifact_digest=_DIGEST_A,
        producer_profile_digest=_DIGEST_B,
        task_result_profile_id="direct-worker-host-supervision-v1",
        maximum_runtime_seconds=691_200,
        locked_profile_canonical_bytes=json.dumps(
            {"task_profile": {} if task_profile is None else task_profile},
            separators=(",", ":"),
            sort_keys=True,
        ).encode(),
    )


def _direct_profile_with_mounts_v1(*, mounts: object) -> OneShotProducerProfileV1:
    """用当前发布继承的七项 mount 形状构造可完整解析的 direct profile。"""

    driver = docker_drivers.registered_one_shot_docker_drivers_v1()[OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER]
    locked_profile = {
        "task_profile": {
            "network_addresses": ["knowledge_data:172.30.1.40"],
            "network_addresses_by_task": {"knowledge_version_build": "knowledge_embedding:172.30.2.40"},
            "import_slot_addresses": ["knowledge_data:172.30.1.41", "knowledge_data:172.30.1.42"],
            "mounts": mounts,
            "file_secret_ids": [],
        },
        "runtime": {
            "uid": 10020,
            "gid": 10020,
            "maximum_runtime_seconds": 691_200,
        },
        "runtime_resource_profile": {
            "cpu_limit": "4",
            "memory_limit": "8GiB",
            "pids_limit": 768,
            "tmpfs_mounts": [
                {
                    "path": "/tmp",
                    "size_mib": 256,
                    "uid": 10020,
                    "gid": 10020,
                    "mode": "0700",
                    "mount_options": ["nodev", "noexec", "nosuid"],
                }
            ],
        },
        "producer_artifact_identity": {
            "identity_kind": "derived_binding",
            "identity_code": "knowledge-project-service-image-digest",
        },
        "producer_registry_entry": {
            "driver_code": driver.driver_code,
            "absolute_entrypoint_argv": list(driver.entrypoint),
            "allowed_action_codes": sorted(driver.allowed_action_codes),
        },
        "secret_file_profiles": {"consumed": {}},
    }
    return OneShotProducerProfileV1(
        task_type=OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER,
        producer_artifact_digest=_DIGEST_A,
        producer_profile_digest=_DIGEST_B,
        task_result_profile_id="direct-worker-host-supervision-v1",
        maximum_runtime_seconds=691_200,
        locked_profile_canonical_bytes=json.dumps(
            locked_profile,
            separators=(",", ":"),
            sort_keys=True,
        ).encode(),
    )


def _resolved_direct_profile_v1(
    *,
    consumed_secret_profiles: tuple[_profiles.ResolvedSecretFileV1, ...] = (),  # noqa: SLF001
) -> _profiles.ResolvedProducerV1:  # noqa: SLF001
    """构造 direct launch 测试消费的完整宿主 profile。"""

    driver = docker_drivers.registered_one_shot_docker_drivers_v1()[OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER]
    return replace(
        _resolved_profile_v1(),
        entrypoint=driver.entrypoint,
        uid=10020,
        gid=10020,
        maximum_runtime_seconds=691_200,
        network_addresses=(("knowledge_data", "172.30.1.40"),),
        import_data_address=("knowledge_data", "172.30.1.41"),
        network_addresses_by_task=(
            (
                "knowledge_version_build",
                ("knowledge_embedding", "172.30.2.40"),
            ),
        ),
        allowed_action_codes=driver.allowed_action_codes,
        consumed_secret_profiles=consumed_secret_profiles,
    )


@dataclass(frozen=True, slots=True)
class _DirectLaunchHarnessV1:
    engine: PosixDockerOneShotHostTaskEngineV1
    spec: OneShotDirectHostLaunchSpecV1
    input_root: Path
    events: list[str]
    mounts: list[tuple[Path, str, bool]]
    network_events: list[tuple[str, tuple[tuple[str, str], ...]]]


def _portable_direct_launch_harness_v1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    operation_kind: ImportBuildOperationKindV1,
    ack_failure: bool = False,
    removal_failure: bool = False,
) -> _DirectLaunchHarnessV1:
    """复用一次可移植 direct launch，保留真实生命周期顺序而不伪造 POSIX owner。"""

    input_root = tmp_path / "task-input"
    input_root.mkdir()
    state_root = tmp_path / "task-state"
    state_root.mkdir()
    task_input = _direct_task_input_v1(operation_kind)
    profile = _direct_profile_v1(task_profile={"mounts": _DIRECT_SERVICE_MOUNTS})
    spec = OneShotDirectHostLaunchSpecV1(
        profile=profile,
        task_input=task_input,
        dispatch_ticket="A" * 43,
        server_labels=direct_one_shot_server_labels_v1(task_input, profile=profile),
    )
    events: list[str] = []
    mounts: list[tuple[Path, str, bool]] = []
    network_events: list[tuple[str, tuple[tuple[str, str], ...]]] = []
    factory = _BrokerProcessFactoryProbe(
        events=events,
        ack_failure=(LocalLauncherFailure("content_task_broker_parent_ack_invalid") if ack_failure else None),
    )

    def run_docker(arguments: Sequence[str], *_args: object) -> subprocess.CompletedProcess[str]:
        if arguments[1] == "ps":
            return subprocess.CompletedProcess(arguments, 0, stdout="", stderr="")
        events.append("docker-create")
        return subprocess.CompletedProcess(arguments, 0, stdout="c" * 64, stderr="")

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference=_IMAGE_REFERENCE,
        project_image_manifest_digest=_DIGEST_A,
        document_processing_artifacts=_document_processing_artifacts_v1(),
        tokenizer_binding=_TOKENIZER_BINDING,
        task_input_root=input_root.resolve(),
        task_state_root=state_root.resolve(),
        command_runner=run_docker,
        import_package_ref_resolver=lambda *_args: _PACKAGE_REF,
        boottime_ns=lambda: 200,
        content_task_broker_process_factory=factory,
    )

    def create_command(
        selected_spec: OneShotDirectHostLaunchSpecV1,
        selected_resolved: _profiles.ResolvedProducerV1,  # noqa: SLF001
        selected_mounts: Sequence[tuple[Path, str, bool]],
    ) -> tuple[str, ...]:
        mounts.extend(selected_mounts)
        network_events.append(
            (
                "create",
                task_engine_adapter._network_addresses_for_spec_v1(  # noqa: SLF001
                    selected_spec,
                    selected_resolved,
                ),
            )
        )
        return str(engine._docker), "create"  # noqa: SLF001

    def connect_networks(
        _container_id: str,
        network_plan: DockerNetworkPlanV1,
    ) -> None:
        network_events.append(("connect", network_plan.network_addresses))

    def verify_created(
        _container_id: str,
        _spec: object,
        _resolved: object,
        _mounts: object,
        *,
        expected_network_addresses: Sequence[tuple[str, str]] | None = None,
    ) -> None:
        network_events.append(("inspect", tuple(expected_network_addresses or ())))
        events.append("docker-inspect")

    def remove_parent(_container_id: str) -> bool:
        events.append("parent-remove")
        if removal_failure:
            raise LocalLauncherFailure("docker-remove-failed")
        return True

    def write_runtime(path: Path, payload: bytes, mode: int, **_deployment: object) -> None:
        _portable_write_create_new_v1(path, payload, mode)
        if path.parent == state_root:
            is_container_id = payload == ("c" * 64 + "\n").encode("ascii")
            events.append("direct-ledger-id" if is_container_id else "direct-ledger-record")

    monkeypatch.setattr(engine._profile_resolver, "resolve", lambda _profile: _resolved_direct_profile_v1())
    monkeypatch.setattr(engine, "_preflight_resolved_v1", lambda *_args: None)
    monkeypatch.setattr(engine, "_direct_service_mounts_v1", lambda *_args: ())
    monkeypatch.setattr(engine, "_prepare_direct_storage_v1", lambda *_args: None)
    monkeypatch.setattr(engine, "_current_process_identity_v1", lambda: (1234, 5678))
    monkeypatch.setattr(engine, "_create_command_v1", create_command)
    monkeypatch.setattr(engine, "_connect_secondary_networks_v1", connect_networks)
    monkeypatch.setattr(engine, "_verify_created_v1", verify_created)
    monkeypatch.setattr(engine, "_start_container_v1", lambda *_args: events.append("docker-start"))
    monkeypatch.setattr(
        engine,
        "_remove_container_and_require_absent_v1",
        remove_parent,
    )
    monkeypatch.setattr(task_engine_adapter, "_read_boot_id_v1", lambda _path: task_input.host_boot_id)
    monkeypatch.setattr(_task_files, "_mkdir_exact_v1", _portable_mkdir_exact_v1)
    monkeypatch.setattr(_task_files, "_write_create_new_v1", write_runtime)
    _install_portable_direct_recovery_io_v1(monkeypatch, write_runtime)
    monkeypatch.setattr(_task_files, "_verify_root_anchored_mount_source_v1", lambda _path, **_deployment: None)
    monkeypatch.setattr(
        task_engine_adapter,
        "reconcile_content_task_broker_operation_root_v1",
        lambda *_args, **_deployment: None,
    )
    monkeypatch.setattr(_task_files, "_read_owned_file_v1",
        lambda path, **_kwargs: path.read_bytes(),
    )
    monkeypatch.setattr(os, "chown", lambda *_args: None, raising=False)
    monkeypatch.setattr(task_engine_adapter, "_require_secret_file_v1", lambda *_args, **_kwargs: None)
    if ack_failure:
        cleanup = engine._cleanup_direct_runtime_v1  # noqa: SLF001

        def cleanup_and_record(
            directory: Path, files: tuple[Path, ...], *, remove_directory: bool, **_deployment: object
        ) -> None:
            cleanup(directory, files, remove_directory=remove_directory)
            events.append("runtime-cleanup")

        monkeypatch.setattr(engine, "_cleanup_direct_runtime_v1", cleanup_and_record)
    return _DirectLaunchHarnessV1(engine, spec, input_root, events, mounts, network_events)


def test_direct_instance_is_removed_after_client_disconnect_and_worker_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """kbctl 断开后由宿主 owner 观察退出，并删除精确容器和直接工作临时文件。"""

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference="example.invalid/project@" + _DIGEST_A,
        project_image_manifest_digest=_DIGEST_A,
        command_runner=lambda *_args: subprocess.CompletedProcess((), 0, stdout="", stderr=""),
        boottime_ns=lambda: 200,
    )
    task_input = ImportBuildWorkerInputV1(
        launcher_invocation_ref=_INVOCATION_REF,
        task_code=OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER,
        candidate_lock_digest=_DIGEST_A,
        version_manifest_digest=_DIGEST_B,
        host_boot_id="12345678-1234-4234-8234-123456789abc",
        preclaim_boottime_ns=100,
        profile_deadline_boottime_ns=691_500_000_000_100,
        operation_deadline_boottime_ns=691_200_000_000_100,
        operation_kind=ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING,
        authority_binding=ImportPackageIdentityContextBindingV1(
            operation_ref="018f0a12-3459-7abc-8123-456789abcdef",
            space_ref="018f0a12-345a-7abc-8123-456789abcdef",
            manifest_digest=_DIGEST_A,
        ),
    )
    profile = OneShotProducerProfileV1(
        task_type=OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER,
        producer_artifact_digest=_DIGEST_A,
        producer_profile_digest=_DIGEST_B,
        task_result_profile_id="direct-worker-host-supervision-v1",
        maximum_runtime_seconds=691_200,
        locked_profile_canonical_bytes=b"{}",
    )
    runtime_directory = Path("/run/lyraflock-kb/task-input") / task_input.authority_binding.operation_ref
    runtime_file = runtime_directory / "import-build-task.json"
    engine._direct_instances[task_input.authority_binding.operation_ref] = (  # noqa: SLF001
        task_engine_adapter._DirectEngineInstanceV1(  # noqa: SLF001
            task_input=task_input,
            profile=profile,
            container_id="a" * 64,
            runtime_directory=runtime_directory,
            runtime_files=(runtime_file,),
            recovery_record_path=Path("/run/lyraflock-kb/task-broker-state/direct-operation.json"),
            recovery_container_id_path=Path("/run/lyraflock-kb/task-broker-state/direct-operation.container-id"),
        )
    )
    removals: list[str] = []
    cleanups: list[tuple[Path, tuple[Path, ...]]] = []

    def remove_container(container_id: str) -> bool:
        removals.append(container_id)
        return True

    def cleanup_runtime(
        directory: Path, files: tuple[Path, ...], *, remove_directory: bool, **_deployment: object
    ) -> None:
        if remove_directory:
            cleanups.append((directory, files))

    monkeypatch.setattr(
        engine,
        "_inspect_lifecycle_v1",
        lambda _container_id: (OneShotContainerLifecycleV1.EXITED, None, None, 0),
    )
    monkeypatch.setattr(
        engine,
        "_remove_container_and_require_absent_v1",
        remove_container,
    )
    monkeypatch.setattr(
        engine,
        "_cleanup_direct_runtime_v1",
        cleanup_runtime,
    )
    monkeypatch.setattr(engine, "_cleanup_direct_recovery_record_v1", lambda *_args, **_deployment: None)
    monkeypatch.setattr(task_engine_adapter, "_read_boot_id_v1", lambda _path: task_input.host_boot_id)

    engine.supervise_after_client_exit()

    assert removals == ["a" * 64]
    assert cleanups == [(runtime_directory, (runtime_file,))]
    assert engine._direct_instances == {}  # noqa: SLF001


@pytest.mark.skipif(os.name != "posix", reason="validates POSIX owner-FD lifetime")
@pytest.mark.parametrize("record_retired", (False, True), ids=("retryable", "final-unlinked"))
def test_direct_supervision_record_failure_keeps_lock_only_for_retryable_instance(
    monkeypatch: pytest.MonkeyPatch,
    record_retired: bool,
) -> None:
    """最终名称尚在时保留实例/锁；名称已删除时退役实例并关闭旧 inode。"""

    # 此节点只检查 owner FD 的退役边界；导入任务不要求知识版本成功后的 canonical 发布证明。
    task_input = _direct_task_input_v1(ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING)
    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference=_IMAGE_REFERENCE,
        project_image_manifest_digest=_DIGEST_A,
        boottime_ns=lambda: 200,
    )
    recovery_descriptor, peer_descriptor = os.pipe()
    os.close(peer_descriptor)
    recovery_lock = _task_files.OwnedFileDescriptorV1(recovery_descriptor)
    engine._direct_instances[_OPERATION_REF] = task_engine_adapter._DirectEngineInstanceV1(  # noqa: SLF001
        task_input=task_input,
        profile=_direct_profile_v1(),
        container_id="a" * 64,
        runtime_directory=Path("/run/lyraflock-kb/task-input") / _OPERATION_REF,
        runtime_files=(),
        recovery_record_path=Path("/run/lyraflock-kb/task-broker-state") / f"direct-{_OPERATION_REF}.json",
        recovery_container_id_path=Path("/run/lyraflock-kb/task-broker-state")
        / f"direct-{_OPERATION_REF}.container-id",
        recovery_lock=recovery_lock,
    )
    monkeypatch.setattr(
        engine,
        "_inspect_lifecycle_v1",
        lambda _container_id: (OneShotContainerLifecycleV1.EXITED, None, None, 0),
    )
    monkeypatch.setattr(engine, "_remove_container_and_require_absent_v1", lambda _container_id: True)
    monkeypatch.setattr(engine, "_cleanup_direct_runtime_v1", lambda *_args, **_kwargs: None)

    def fail_record_cleanup(*_args: object, **_deployment: object) -> None:
        raise task_engine_adapter._DirectRecoveryRecordCleanupFailureV1(  # noqa: SLF001
            record_retired=record_retired
        )

    monkeypatch.setattr(engine, "_cleanup_direct_recovery_record_v1", fail_record_cleanup)
    try:
        with pytest.raises(LocalLauncherFailure, match="broker_runtime_cleanup_failed"):
            engine.supervise_after_client_exit()
        assert (_OPERATION_REF in engine._direct_instances) is (not record_retired)  # noqa: SLF001
        if record_retired:
            with pytest.raises(OSError):
                os.fstat(recovery_descriptor)
        else:
            os.fstat(recovery_descriptor)
    finally:
        recovery_lock.close()


@pytest.mark.parametrize(
    "lifecycle, exit_code, now_boottime_ns, failure_code, expected_removals, receipt",
    [
        (OneShotContainerLifecycleV1.EXITED, 65, 200, "direct_worker_failed", ["a" * 64], None),
        pytest.param(
            OneShotContainerLifecycleV1.EXITED, 70, 200, "import_package_invalid", ["a" * 64],
            (1, "import_package_invalid"), id="valid-worker-receipt",
        ),
        pytest.param(
            OneShotContainerLifecycleV1.EXITED, 70, 200, "direct_worker_failed", ["a" * 64],
            (True, "import_package_invalid"), id="boolean-worker-version",
        ),
        pytest.param(
            OneShotContainerLifecycleV1.EXITED, 70, 200, "direct_worker_failed", ["a" * 64],
            (1.0, "import_package_invalid"), id="float-worker-version",
        ),
        pytest.param(
            OneShotContainerLifecycleV1.EXITED, 70, 200, "direct_worker_failed", ["a" * 64],
            (1, "Worker.IO-Error"), id="general-log-code",
        ),
        pytest.param(
            OneShotContainerLifecycleV1.EXITED, 70, 200, "direct_worker_failed", ["a" * 64],
            "[" * 16384 + "0" + "]" * 16384, id="deep-worker-json",
        ),
        pytest.param(
            OneShotContainerLifecycleV1.EXITED, 70, 200, "direct_worker_failed", ["a" * 64],
            '{"schema_version":true,"schema_version":1,"state":"failed","failure_code":"import_package_invalid"}',
            id="duplicate-worker-key",
        ),
        (OneShotContainerLifecycleV1.ABSENT, None, 200, "direct_worker_exit_unverified", [], None),
        (
            OneShotContainerLifecycleV1.RUNNING,
            None,
            691_200_000_000_100,
            "direct_worker_deadline_exceeded",
            ["a" * 64],
            None,
        ),
    ],
)
def test_direct_supervision_cleans_then_fails_for_nonzero_absent_or_deadline(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    lifecycle: OneShotContainerLifecycleV1,
    exit_code: int | None,
    now_boottime_ns: int,
    failure_code: str,
    expected_removals: list[str],
    receipt: tuple[int | float, str] | str | None,
) -> None:
    """父工作非零、未观测消失或超时都先精确清理；仅有效回执细化失败分类。"""

    from contextlib import nullcontext

    from knowledge_base.adapters.execution import runtime_log_forwarder

    # 本测试的 Docker 边界由 command_runner 提供；独立日志跟随不能访问真实宿主。
    monkeypatch.setattr(runtime_log_forwarder, "forward_task_logs_v1", lambda *_args: nullcontext())

    task_input = _direct_task_input_v1(ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING)
    runtime_directory = Path("/run/lyraflock-kb/task-input") / _OPERATION_REF
    runtime_file = runtime_directory / "import-build-task.json"
    diagnostic = {
        "diagnostic": "runtime_failure_location",
        "causes": [{"exception_type": "PermissionError", "module": "inbox.py", "function": "read", "line": 12}],
    }

    def command_runner(command: Sequence[str], *_args: object) -> subprocess.CompletedProcess[str]:
        if "logs" in command and receipt is not None:
            lines = [
                "private source text must stay out of the journal",
                receipt if isinstance(receipt, str) else json.dumps(
                    {"schema_version": receipt[0], "state": "failed", "failure_code": receipt[1]}
                ),
                json.dumps({**diagnostic, "message": "private exception text"}),
                json.dumps(diagnostic),
            ]
            return subprocess.CompletedProcess(command, 0, stdout="\n".join(lines), stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference="example.invalid/project@" + _DIGEST_A,
        project_image_manifest_digest=_DIGEST_A,
        command_runner=command_runner,
        boottime_ns=lambda: now_boottime_ns,
    )
    engine._direct_instances[_OPERATION_REF] = task_engine_adapter._DirectEngineInstanceV1(  # noqa: SLF001
        task_input=task_input,
        profile=_direct_profile_v1(),
        container_id="a" * 64,
        runtime_directory=runtime_directory,
        runtime_files=(runtime_file,),
        recovery_record_path=Path("/run/lyraflock-kb/task-broker-state/direct-operation.json"),
        recovery_container_id_path=Path("/run/lyraflock-kb/task-broker-state/direct-operation.container-id"),
    )
    removals: list[str] = []
    cleanups: list[Path] = []

    def remove_container(container_id: str) -> bool:
        removals.append(container_id)
        return True

    def cleanup_runtime(
        directory: Path, _files: tuple[Path, ...], *, remove_directory: bool, **_deployment: object
    ) -> None:
        if remove_directory:
            cleanups.append(directory)

    monkeypatch.setattr(
        engine,
        "_inspect_lifecycle_v1",
        lambda _container_id: (lifecycle, None, None, exit_code),
    )
    monkeypatch.setattr(
        engine,
        "_remove_container_and_require_absent_v1",
        remove_container,
    )
    monkeypatch.setattr(
        engine,
        "_cleanup_direct_runtime_v1",
        cleanup_runtime,
    )
    monkeypatch.setattr(engine, "_cleanup_direct_recovery_record_v1", lambda *_args, **_deployment: None)
    monkeypatch.setattr(task_engine_adapter, "_read_boot_id_v1", lambda _path: task_input.host_boot_id)

    with pytest.raises(LocalLauncherFailure, match=failure_code):
        engine.supervise_after_client_exit()

    assert removals == expected_removals
    assert cleanups == [runtime_directory]
    assert engine._direct_instances == {}  # noqa: SLF001
    assert capsys.readouterr().err == (json.dumps(diagnostic) + "\n" if receipt is not None else "")


@pytest.mark.parametrize(
    (
        "observation_failure",
        "parent_removed",
        "close_failure",
        "failure_code",
        "expected_events",
        "instance_remains",
    ),
    [
        (
            None,
            True,
            False,
            "content_task_broker_exited",
            ["parent-remove", "broker-close-reap", "runtime-cleanup"],
            False,
        ),
        (None, False, False, "broker_cleanup_failed", ["parent-remove", "broker-close-reap"], True),
        (
            None,
            True,
            True,
            "content_task_broker_cleanup_failed",
            ["parent-remove", "broker-close-reap", "runtime-cleanup"],
            True,
        ),
        (
            "inspect",
            True,
            False,
            "docker-observation-failed",
            ["parent-remove", "broker-close-reap", "runtime-cleanup"],
            False,
        ),
        (
            "broker",
            True,
            False,
            "broker-observation-failed",
            ["parent-remove", "broker-close-reap", "runtime-cleanup"],
            False,
        ),
    ],
)
def test_direct_supervision_stops_parent_before_reaping_early_broker(
    monkeypatch: pytest.MonkeyPatch,
    observation_failure: str | None,
    parent_removed: bool,
    close_failure: bool,
    failure_code: str,
    expected_events: list[str],
    instance_remains: bool,
) -> None:
    """broker 提前退出时即使父删除失败，也必须关闭 FD4 并回收精确 PID。"""

    task_input = _direct_task_input_v1(ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING)
    runtime_directory = Path("/run/lyraflock-kb/task-input") / _OPERATION_REF
    runtime_file = runtime_directory / "import-build-task.json"
    events: list[str] = []
    broker = _BrokerProcessProbe(
        runtime_root=Path("/run/lyraflock-kb/content-task-broker"),
        operation_ref=_OPERATION_REF,
        events=events,
        close_failure=close_failure,
        is_running_failure=observation_failure == "broker",
    )
    broker.running = observation_failure in {"inspect", "broker"}
    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference="example.invalid/project@" + _DIGEST_A,
        project_image_manifest_digest=_DIGEST_A,
        command_runner=lambda *_args: subprocess.CompletedProcess((), 0, stdout="", stderr=""),
        boottime_ns=lambda: 200,
    )
    engine._direct_instances[_OPERATION_REF] = task_engine_adapter._DirectEngineInstanceV1(  # noqa: SLF001
        task_input=task_input,
        profile=_direct_profile_v1(),
        container_id="a" * 64,
        runtime_directory=runtime_directory,
        runtime_files=(runtime_file,),
        recovery_record_path=Path("/run/lyraflock-kb/task-broker-state/direct-operation.json"),
        recovery_container_id_path=Path("/run/lyraflock-kb/task-broker-state/direct-operation.container-id"),
        content_task_broker=broker,
    )

    def remove_parent(_container_id: str) -> bool:
        events.append("parent-remove")
        return parent_removed

    def inspect_parent(_container_id: str) -> tuple[OneShotContainerLifecycleV1, None, None, None]:
        if observation_failure == "inspect":
            raise LocalLauncherFailure("docker-observation-failed")
        return OneShotContainerLifecycleV1.RUNNING, None, None, None

    monkeypatch.setattr(engine, "_inspect_lifecycle_v1", inspect_parent)
    monkeypatch.setattr(
        engine,
        "_remove_container_and_require_absent_v1",
        remove_parent,
    )
    monkeypatch.setattr(
        engine,
        "_cleanup_direct_runtime_v1",
        lambda *_args, **_kwargs: events.append("runtime-cleanup"),
    )
    monkeypatch.setattr(engine, "_cleanup_direct_recovery_record_v1", lambda *_args, **_deployment: None)
    monkeypatch.setattr(task_engine_adapter, "_read_boot_id_v1", lambda _path: task_input.host_boot_id)

    with pytest.raises(LocalLauncherFailure, match=failure_code):
        engine.supervise_after_client_exit()

    assert events == expected_events
    assert (_OPERATION_REF in engine._direct_instances) is instance_remains  # noqa: SLF001


_CONTENT_TASK_BROKER_ROOT_REF = (
    "#/fixed_policies/import_package_processing/content_task_broker_protocol/host_path_resolution_contract"
)


def _direct_mount_v1(
    mount_code: str,
    container_target: str,
    allowed_subtree: str,
    *,
    read_only: bool,
    host_source: str | None = None,
    relative_path: str | None = None,
) -> dict[str, object]:
    """构造七项真实 mount 的共同不可递归、私有传播字段。"""

    row: dict[str, object] = {
        "mount_code": mount_code,
        "container_target": container_target,
        "read_only": read_only,
        "allowed_subtree": allowed_subtree,
        "recursive": False,
        "propagation": "rprivate",
    }
    if (host_source is None) == (relative_path is None):
        raise ValueError("direct mount source")
    if host_source is not None:
        row["host_source"] = host_source
    else:
        row["host_source_root_ref"] = _CONTENT_TASK_BROKER_ROOT_REF
        row["host_source_relative_path"] = relative_path
    return row


_DIRECT_SERVICE_MOUNTS = [
    _direct_mount_v1(
        "build_attempt_staging",
        "/srv/lyraflock-kb/build/<attempt_ref>",
        "current_attempt_only",
        read_only=False,
        host_source="/srv/lyraflock-kb/snapshot-staging/build/<attempt_ref>",
    ),
    _direct_mount_v1(
        "content_task_broker_socket",
        "/run/lyraflock-kb/content-task-broker/broker.sock",
        "exact_current_operation_broker_socket",
        read_only=True,
        relative_path="broker.sock",
    ),
    _direct_mount_v1(
        "document_parser_socket_root",
        "/run/lyraflock-kb/document-parser",
        "exact_current_operation_parser_socket_root",
        read_only=True,
        relative_path="document-parser",
    ),
    _direct_mount_v1(
        "import_operation_identity",
        "/run/secrets/lyraflock-kb-import-operation-identity",
        "exact_current_operation_identity_file",
        read_only=True,
        relative_path="operation-identity.json",
    ),
    _direct_mount_v1(
        "import_package_inbox",
        "/srv/lyraflock-kb/inbox/<import_package_ref>",
        "current_import_package_only",
        read_only=True,
        host_source="/srv/lyraflock-kb/inbox/<import_package_ref>",
    ),
    _direct_mount_v1(
        "space_cas",
        "/srv/lyraflock-kb/cas/<space_ref>",
        "current_space_only",
        read_only=False,
        host_source="/srv/lyraflock-kb/cas/<space_ref>",
    ),
    _direct_mount_v1(
        "embedding_tokenizer_model",
        _TOKENIZER_BINDING.container_root,
        "exact_embedding_revision_only",
        read_only=True,
        host_source="/data/lyraflock-kb/models/qwen3-embedding-0.6b/" + _TOKENIZER_BINDING.identity.revision,
    ),
]


@pytest.mark.parametrize(
    "operation_kind, expected_mounts, expected_resolver_calls",
    [
        (
            ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING,
            [
                (
                    f"/run/lyraflock-kb/content-task-broker/{_OPERATION_REF}/broker.sock",
                    "/run/lyraflock-kb/content-task-broker/broker.sock",
                    False,
                ),
                (
                    f"/run/lyraflock-kb/content-task-broker/{_OPERATION_REF}/document-parser",
                    "/run/lyraflock-kb/document-parser",
                    False,
                ),
                (
                    f"/run/lyraflock-kb/content-task-broker/{_OPERATION_REF}/operation-identity.json",
                    "/run/secrets/lyraflock-kb-import-operation-identity",
                    False,
                ),
                (f"/srv/lyraflock-kb/inbox/{_PACKAGE_REF}", f"/srv/lyraflock-kb/inbox/{_PACKAGE_REF}", False),
                (f"/srv/lyraflock-kb/cas/{_SPACE_LEAF}", f"/srv/lyraflock-kb/cas/{_SPACE_LEAF}", True),
            ],
            [(_SPACE_REF, _DIGEST_A)],
        ),
        (
            ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD,
            [
                (
                    f"/srv/lyraflock-kb/snapshot-staging/build/{_ATTEMPT_REF}",
                    f"/srv/lyraflock-kb/build/{_ATTEMPT_REF}",
                    True,
                ),
                (f"/srv/lyraflock-kb/cas/{_SPACE_LEAF}", f"/srv/lyraflock-kb/cas/{_SPACE_LEAF}", True),
            ],
            [],
        ),
    ],
)
def test_direct_service_mounts_are_exact_and_operation_specific(
    operation_kind: ImportBuildOperationKindV1,
    expected_mounts: list[tuple[str, str, bool]],
    expected_resolver_calls: list[tuple[str, str]],
) -> None:
    """导入仅取得本次代理和资料目录；构建追加本次构建目录与只读冻结模型。"""

    resolver_calls: list[tuple[str, str]] = []

    def resolve_package(space_ref: str, manifest_digest: str) -> str:
        resolver_calls.append((space_ref, manifest_digest))
        return _PACKAGE_REF

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference="example.invalid/project@" + _DIGEST_A,
        project_image_manifest_digest=_DIGEST_A,
        import_package_ref_resolver=resolve_package,
        tokenizer_binding=_TOKENIZER_BINDING,
    )

    profile = _direct_profile_with_mounts_v1(mounts=_DIRECT_SERVICE_MOUNTS)
    resolved = engine._profile_resolver.resolve(profile)  # noqa: SLF001
    mounts = engine._direct_service_mounts_v1(  # noqa: SLF001
        _direct_task_input_v1(operation_kind),
        resolved,
    )

    if operation_kind is ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD:
        expected_mounts = [
            *expected_mounts,
            (
                "/data/lyraflock-kb/models/qwen3-embedding-0.6b/" + _TOKENIZER_BINDING.identity.revision,
                _TOKENIZER_BINDING.container_root,
                False,
            ),
        ]
    assert [(source.as_posix(), target, writable) for source, target, writable in mounts] == expected_mounts
    assert [mount.target.value for mount in resolved.tmpfs_mounts] == ["/tmp"]
    assert [option.value for option in resolved.tmpfs_mounts[0].options] == [
        "nodev",
        "noexec",
        "nosuid",
    ]
    assert resolver_calls == expected_resolver_calls


@pytest.mark.parametrize(
    ("operation_kind", "expected_networks"),
    (
        (
            ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING,
            (("knowledge_data", "172.30.1.41"),),
        ),
        (
            ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD,
            (
                ("knowledge_data", "172.30.1.40"),
                ("knowledge_embedding", "172.30.2.40"),
            ),
        ),
    ),
)
def test_direct_container_networks_are_minimal_for_each_operation(
    operation_kind: ImportBuildOperationKindV1,
    expected_networks: tuple[tuple[str, str], ...],
) -> None:
    """资料处理只连数据网，只有索引构建可以追加嵌入网。"""

    task_input = _direct_task_input_v1(operation_kind)
    profile = _direct_profile_v1(task_profile={})
    spec = OneShotDirectHostLaunchSpecV1(
        profile=profile,
        task_input=task_input,
        dispatch_ticket="A" * 43,
        server_labels=direct_one_shot_server_labels_v1(task_input, profile=profile),
    )
    resolved = _resolved_direct_profile_v1()
    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference=_IMAGE_REFERENCE,
        project_image_manifest_digest=_DIGEST_A,
    )

    selected = task_engine_adapter._network_addresses_for_spec_v1(spec, resolved)  # noqa: SLF001
    container_spec = engine._docker_container_spec_v1(spec, resolved, ())  # noqa: SLF001

    assert selected == expected_networks
    assert container_spec.network_plan.network_addresses == expected_networks
    assert task_engine_adapter._all_network_addresses_v1(resolved) == (  # noqa: SLF001
        ("knowledge_data", "172.30.1.40"),
        ("knowledge_embedding", "172.30.2.40"),
    )


def test_import_package_resolver_failure_is_precreate_mount_failure() -> None:
    """唯一包解析失败不得被误报为 Docker create 结果未知。"""

    docker_calls: list[tuple[str, ...]] = []

    def fail_resolver(_space_ref: str, _manifest_digest: str) -> str:
        raise RuntimeError("package not found")

    def run_docker(arguments: Sequence[str], *_args: object) -> subprocess.CompletedProcess[str]:
        docker_calls.append(tuple(arguments))
        return subprocess.CompletedProcess(arguments, 0, stdout="", stderr="")

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference="example.invalid/project@" + _DIGEST_A,
        project_image_manifest_digest=_DIGEST_A,
        command_runner=run_docker,
        import_package_ref_resolver=fail_resolver,
    )

    with pytest.raises(LocalLauncherFailure) as captured:
        profile = _direct_profile_with_mounts_v1(mounts=_DIRECT_SERVICE_MOUNTS)
        engine._direct_service_mounts_v1(  # noqa: SLF001
            _direct_task_input_v1(ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING),
            engine._profile_resolver.resolve(profile),  # noqa: SLF001
        )

    assert captured.value.failure_code == "import_package_mount_unavailable"
    assert docker_calls == []


def test_current_direct_mount_contract_drift_fails_before_docker() -> None:
    """七项闭集任一值漂移都由精确合同比较在 Docker 前失败关闭。"""

    drifted_mounts = json.loads(json.dumps(_DIRECT_SERVICE_MOUNTS))
    drifted_mounts[1]["host_source_root_ref"] = "#/unregistered/root"
    docker_calls: list[tuple[str, ...]] = []

    def run_docker(arguments: Sequence[str], *_args: object) -> subprocess.CompletedProcess[str]:
        docker_calls.append(tuple(arguments))
        return subprocess.CompletedProcess(arguments, 0, stdout="", stderr="")

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference=_IMAGE_REFERENCE,
        project_image_manifest_digest=_DIGEST_A,
        command_runner=run_docker,
    )

    with pytest.raises(LocalLauncherFailure) as captured:
        engine._profile_resolver.resolve(  # noqa: SLF001
            _direct_profile_with_mounts_v1(mounts=drifted_mounts)
        )

    assert captured.value.failure_code == "task_profile_invalid:kb-import-build-worker"
    assert docker_calls == []


@pytest.mark.parametrize("capacity_failure", (False, True), ids=("capacity-ok", "capacity-failed"))
def test_broker_capacity_check_precedes_operation_directory_side_effect(
    monkeypatch: pytest.MonkeyPatch,
    capacity_failure: bool,
) -> None:
    """首次容量公式必须在创建 operation 目录前完成；不足时保持零副作用。"""

    events: list[str] = []

    class CapacityProbe:
        def require_capacity(self, _runtime_root: Path) -> None:
            events.append("capacity")
            if capacity_failure:
                raise LocalLauncherFailure("content_task_broker_capacity_unavailable")

    def stop_at_create(_path: Path, **_deployment: object) -> None:
        events.append("create-operation")
        raise LocalLauncherFailure("stop-after-capacity")

    monkeypatch.setattr(broker_process_adapter, "_require_root_process_capability_v1", lambda: None)
    monkeypatch.setattr(broker_process_adapter, "_require_managed_runtime_root_v1", lambda _root, **_deployment: None)
    monkeypatch.setattr(broker_process_adapter, "_require_launcher_v1", lambda _path: None)
    monkeypatch.setattr(broker_process_adapter, "_create_operation_directory_v1", stop_at_create)
    monkeypatch.setattr(os, "lstat", lambda _path: os.stat_result((0,) * 10))
    factory = broker_process_adapter.PosixContentTaskBrokerProcessFactoryV1(
        runtime_root=Path("/run/lyraflock-kb/content-task-broker"),
        boottime_ns=lambda: 200,
        capacity_probe=CapacityProbe(),
    )
    expected_failure = "content_task_broker_capacity_unavailable" if capacity_failure else "stop-after-capacity"
    with pytest.raises(LocalLauncherFailure, match=expected_failure):
        factory.start(_direct_task_input_v1(ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING))
    assert events == (["capacity"] if capacity_failure else ["capacity", "create-operation"])


@pytest.mark.parametrize(
    "cleanup_stage",
    ("duplicate_close", "file_actions_destroy"),
)
def test_spawn_cleanup_failure_returns_exact_pid_ownership(
    monkeypatch: pytest.MonkeyPatch,
    cleanup_stage: str,
) -> None:
    """spawn 后的本地清理异常必须连同精确 PID 移交，且不在底层阻塞回收。"""

    duplicates = iter((10, 11, 12, 13))
    closed: list[int] = []

    def close_descriptor(descriptor: int) -> None:
        closed.append(descriptor)
        if cleanup_stage == "duplicate_close" and descriptor == 12:
            raise OSError("injected close failure")

    monkeypatch.setattr(broker_process_adapter, "_require_spawn_platform_v1", lambda: None)
    monkeypatch.setattr(broker_process_adapter, "_duplicate_cloexec_v1", lambda _fd: next(duplicates))
    monkeypatch.setattr(
        broker_process_adapter,
        "_posix_spawn_with_chdir_v1",
        lambda **_kwargs: broker_process_adapter._PosixSpawnOutcomeV1(  # noqa: SLF001
            4242,
            OSError("injected file-actions destroy failure") if cleanup_stage == "file_actions_destroy" else None,
        ),
    )
    monkeypatch.setattr(os, "close", close_descriptor)

    spawned = broker_process_adapter._spawn_v1(  # noqa: SLF001
        operation_directory=Path("/run/lyraflock-kb/content-task-broker") / _OPERATION_REF,
        identity_descriptor=3,
        control_descriptor=4,
        identity_lock_descriptor=5,
        authority_descriptor=6,
        child_signal_mask=set(),
    )
    assert closed == [13, 12, 11, 10]
    assert spawned.pid == 4242
    assert isinstance(spawned.source_close_error, OSError)


def test_factory_source_close_failure_uses_transferred_handle_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """factory 已取得 PID 后的本地关闭异常必须通过 handle 回收 FD4/PID/root。"""

    events: list[str] = []
    handle = _BrokerProcessProbe(
        runtime_root=Path("/run/lyraflock-kb/content-task-broker"),
        operation_ref=_OPERATION_REF,
        events=events,
    )
    monkeypatch.setattr(
        broker_process_adapter,
        "_close_optional_spawn_parent_sources_v1",
        lambda *_args: None,
    )
    with pytest.raises(LocalLauncherFailure, match="content_task_broker_descriptor_cleanup_failed"):
        broker_process_adapter._finish_spawn_ownership_transfer_v1(  # noqa: SLF001
            cast(socket.socket, object()),
            123,
            handle,
            identity_lock_descriptor=124,
            spawn_source_close_error=OSError("injected source close failure"),
        )
    assert events == ["broker-close-reap"]


def test_factory_retries_transferred_handle_when_source_and_cleanup_fail_together(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """source 关闭与首次 handle 清理同时失败时，factory 仍持有并重试同一 handle。"""

    class CapacityProbe:
        def require_capacity(self, _runtime_root: Path) -> None:
            return None

    class SocketProbe:
        def __init__(self, descriptor: int) -> None:
            self._descriptor = descriptor
            self.closed = False

        def set_inheritable(self, _inheritable: bool) -> None:
            return None

        def fileno(self) -> int:
            return self._descriptor

        def close(self) -> None:
            self.closed = True

    class RelayProbe:
        child_descriptor = 42

        def __init__(self, **_kwargs: object) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(broker_process_adapter, "OperationAuthorityRelayV1", RelayProbe)

    class HandleProbe:
        def __init__(self) -> None:
            self.calls = 0
            self.control: SocketProbe | None = None
            self.authority: RelayProbe | None = None
            self.operation_directory: Path | None = None

        def close_and_reap(self) -> int:
            self.calls += 1
            if self.authority is not None:
                self.authority.close()
            if self.control is not None:
                self.control.close()
            if self.calls <= 2:
                raise LocalLauncherFailure("transient-handle-cleanup")
            assert self.operation_directory is not None
            (self.operation_directory / "operation-identity.json").unlink()
            self.operation_directory.rmdir()
            return 0

    runtime_root = tmp_path / "content-task-broker"
    runtime_root.mkdir()
    parent = SocketProbe(40)
    child = SocketProbe(41)
    handle = HandleProbe()

    def build_handle(**values: object) -> HandleProbe:
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        handle.control = cast(SocketProbe, values["_control"])
        # 故障注入替身：以本用例受控 relay 记录关闭顺序，不运行真实宿主授权。
        handle.authority = cast(RelayProbe, values["_authority_relay"])
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        handle.operation_directory = cast(Path, values["operation_directory"])
        return handle

    # 本用例只核对源描述符与 handle 清理；信号端口独立替换。
    monkeypatch.setattr(
        broker_process_adapter,
        "_block_ownership_transfer_signals_v1",
        lambda: SimpleNamespace(previous=set(), restore=lambda: None),
    )
    monkeypatch.setattr(broker_process_adapter, "_require_root_process_capability_v1", lambda: None)
    monkeypatch.setattr(broker_process_adapter, "_require_managed_runtime_root_v1", lambda _root, **_deployment: None)
    monkeypatch.setattr(broker_process_adapter, "_require_launcher_v1", lambda _path: None)
    monkeypatch.setattr(
        broker_process_adapter, "_create_operation_directory_v1", lambda path, **_deployment: path.mkdir()
    )
    monkeypatch.setattr(
        broker_process_adapter,
        "_write_operation_identity_v1",
        lambda path, payload, **_deployment: path.write_bytes(payload),
    )
    monkeypatch.setattr(broker_process_adapter, "verify_content_task_broker_operation_root_v1", lambda *_a, **_k: None)
    monkeypatch.setattr(broker_process_adapter, "verify_content_task_broker_mount_source_v1", lambda *_a, **_k: None)
    monkeypatch.setattr(broker_process_adapter, "_read_identity_file_v1", lambda path: path.read_bytes())
    monkeypatch.setattr(
        broker_process_adapter,
        "_open_locked_operation_identity_v1",
        lambda *_args, **_kwargs: 14,
    )
    monkeypatch.setattr(broker_process_adapter, "_sealed_identity_v1", lambda _payload: 13)
    monkeypatch.setattr(socket, "AF_UNIX", 1, raising=False)
    monkeypatch.setattr(socket, "SOCK_SEQPACKET", 5, raising=False)
    monkeypatch.setattr(socket, "socketpair", lambda *_args: (parent, child))
    monkeypatch.setattr(
        broker_process_adapter,
        "_spawn_v1",
        lambda **_kwargs: broker_process_adapter._SpawnedProcessV1(  # noqa: SLF001
            4242,
            OSError("injected source close failure"),
        ),
    )
    monkeypatch.setattr(broker_process_adapter, "_close_descriptors_v1", lambda *_descriptors: None)
    monkeypatch.setattr(broker_process_adapter, "_PosixContentTaskBrokerProcessHandleV1", build_handle)
    factory = broker_process_adapter.PosixContentTaskBrokerProcessFactoryV1(
        runtime_root=runtime_root,
        boottime_ns=lambda: 200,
        capacity_probe=CapacityProbe(),
    )

    with pytest.raises(LocalLauncherFailure, match="content_task_broker_cleanup_failed"):
        factory.start(_direct_task_input_v1(ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING))

    assert handle.calls == 2
    assert len(factory._cleanup_debts) == 1  # noqa: SLF001
    assert id(factory._cleanup_debts[0]) == id(handle)  # noqa: SLF001
    assert parent.closed is True
    assert child.closed is True
    assert (runtime_root / _OPERATION_REF).exists()

    factory._drain_cleanup_debts_v1()  # noqa: SLF001

    assert handle.calls == 3
    assert factory._cleanup_debts == []  # noqa: SLF001
    assert not (runtime_root / _OPERATION_REF).exists()


def test_process_handle_retries_wait_and_operation_root_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FD4 已关后仍重试暂态 wait，已回收后仍重试未完成的闭集清理。"""

    task_input = _direct_task_input_v1(ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING)
    operation = broker_process_adapter._operation_identity_from_task_input_v1(task_input)  # noqa: SLF001
    snapshot = os.stat_result((0,) * 10)
    control_descriptor, peer_descriptor = os.pipe()
    os.close(peer_descriptor)
    with os.fdopen(control_descriptor, "rb") as control:
        handle = broker_process_adapter._PosixContentTaskBrokerProcessHandleV1(  # noqa: SLF001
            pid=4242,
            operation_directory=Path("/run/lyraflock-kb/content-task-broker") / _OPERATION_REF,
            _control=cast(socket.socket, control),
            _operation=operation,
            _runtime_root_snapshot=snapshot,
            _operation_directory_snapshot=snapshot,
            _operation_identity_snapshot=snapshot,
            _boottime_ns=lambda: 200,
        )
        events: list[str] = []

        def wait_for_exit(
            selected: broker_process_adapter._PosixContentTaskBrokerProcessHandleV1,  # noqa: SLF001
        ) -> None:
            assert control.closed
            events.append("wait")
            if events.count("wait") == 1:
                raise LocalLauncherFailure("transient-wait-failure")
            selected._wait_status = 0  # noqa: SLF001

        def cleanup_root(_selected: object) -> None:
            events.append("cleanup")
            if events.count("cleanup") == 1:
                raise LocalLauncherFailure("content_task_broker_cleanup_members_remain")

        monkeypatch.setattr(type(handle), "_wait_for_exit_v1", wait_for_exit)
        monkeypatch.setattr(type(handle), "_cleanup_operation_root_v1", cleanup_root)

        with pytest.raises(LocalLauncherFailure, match="transient-wait-failure"):
            handle.close_and_reap()
        with pytest.raises(LocalLauncherFailure, match="content_task_broker_cleanup_members_remain"):
            handle.close_and_reap()
        assert handle.close_and_reap() == 0
        with pytest.raises(OSError):
            os.fstat(control_descriptor)
    assert events == ["wait", "wait", "cleanup", "cleanup"]


@pytest.mark.skipif(
    sys.platform != "linux" or os.geteuid() != 0 or os.getegid() != 0,
    reason="需要 root Linux 的 dirfd 与 flock",
)
@pytest.mark.requires_root
def test_process_cleanup_retries_after_identity_unlink_and_transient_rmdir(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """身份文件已删除后，目录删除暂态失败仍可在同一 handle 上安全重试。"""

    task_input = _direct_task_input_v1(ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING)
    operation = broker_process_adapter._operation_identity_from_task_input_v1(task_input)  # noqa: SLF001
    # 清理进度断言使用 root 组，实际 inode、权限与存活锁照常核验。
    monkeypatch.setattr(broker_process_adapter, "IMPORT_BUILD_WORKER_GID_V1", 0)
    runtime_root = tmp_path / "content-task-broker"
    operation_directory = runtime_root / operation.operation_ref
    runtime_root.mkdir(mode=0o700)
    operation_directory.mkdir(mode=0o710)
    operation_directory.chmod(0o710)
    identity_path = operation_directory / "operation-identity.json"
    identity_path.write_bytes(operation.canonical_bytes)
    identity_path.chmod(0o440)
    control_descriptor, peer_descriptor = os.pipe()
    os.close(peer_descriptor)
    with os.fdopen(control_descriptor, "rb") as control:
        handle = broker_process_adapter._PosixContentTaskBrokerProcessHandleV1(  # noqa: SLF001
            pid=4242,
            operation_directory=operation_directory,
            _control=cast(socket.socket, control),
            _operation=operation,
            _runtime_root_snapshot=os.lstat(runtime_root),
            _operation_directory_snapshot=os.lstat(operation_directory),
            _operation_identity_snapshot=os.lstat(identity_path),
            _boottime_ns=lambda: operation.parent_started_boottime_ns + 1,
            _wait_status=0,
        )
        original_rmdir = os.rmdir
        attempts = 0

        def transient_rmdir(path: str | Path, *, dir_fd: int | None = None) -> None:
            nonlocal attempts
            if path == operation.operation_ref and dir_fd is not None and attempts == 0:
                attempts += 1
                raise OSError("transient rmdir failure")
            original_rmdir(path, dir_fd=dir_fd)

        monkeypatch.setattr(os, "rmdir", transient_rmdir)

        with pytest.raises(LocalLauncherFailure, match="content_task_broker_cleanup_failed"):
            handle.close_and_reap()

        assert attempts == 1
        assert not identity_path.exists()
        assert operation_directory.exists()
        assert handle.close_and_reap() == 0
        assert not operation_directory.exists()
        assert control.closed


def test_process_shutdown_grace_covers_exact_child_cleanup_and_operation_deadline() -> None:
    """自然退出至少覆盖精确删除，并在操作仍有余量时受 120 秒上界约束。"""

    task_input = _direct_task_input_v1(ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING)
    operation = broker_process_adapter._operation_identity_from_task_input_v1(task_input)  # noqa: SLF001

    assert (
        broker_process_adapter._controlled_stop_grace_ns_v1(  # noqa: SLF001
            operation,
            current_boottime_ns=operation.parent_deadline_boottime_ns,
        )
        == 65 * 1_000_000_000
    )
    assert (
        broker_process_adapter._controlled_stop_grace_ns_v1(  # noqa: SLF001
            operation,
            current_boottime_ns=operation.parent_started_boottime_ns + 1,
        )
        == 120 * 1_000_000_000
    )


def test_process_sigkill_reap_is_bounded_and_keeps_handle_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SIGKILL 后 D-state 子进程不可回收时必须有界失败且保留精确 PID 所有权。"""

    task_input = _direct_task_input_v1(ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING)
    operation = broker_process_adapter._operation_identity_from_task_input_v1(task_input)  # noqa: SLF001
    snapshot = os.stat_result((0,) * 10)
    handle = broker_process_adapter._PosixContentTaskBrokerProcessHandleV1(  # noqa: SLF001
        pid=4242,
        operation_directory=Path("/run/lyraflock-kb/content-task-broker") / _OPERATION_REF,
        _control=cast(socket.socket, object()),
        _operation=operation,
        _runtime_root_snapshot=snapshot,
        _operation_directory_snapshot=snapshot,
        _operation_identity_snapshot=snapshot,
        _boottime_ns=lambda: operation.parent_deadline_boottime_ns,
        _sigkill_sent=True,
    )
    monotonic_values = iter((0, 5 * 1_000_000_000))
    monkeypatch.setattr(type(handle), "is_running", lambda _self: True)
    monkeypatch.setattr(time, "monotonic_ns", lambda: next(monotonic_values))
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    with pytest.raises(LocalLauncherFailure, match="content_task_broker_process_reap_timeout"):
        handle._wait_for_exit_v1()  # noqa: SLF001

    assert handle._sigkill_sent is True  # noqa: SLF001
    assert handle._wait_status is None  # noqa: SLF001


def test_process_operation_identity_encodes_full_uint64_boottime_as_text() -> None:
    """sealed FD3 身份可到 uint64 上限，且两个时钟字段都不进入 JSON number。"""

    maximum = (1 << 64) - 1
    duration = 691_200 * 1_000_000_000
    task_input = replace(
        _direct_task_input_v1(ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING),
        preclaim_boottime_ns=maximum - duration,
        operation_deadline_boottime_ns=maximum,
        profile_deadline_boottime_ns=maximum,
    )
    operation = broker_process_adapter._operation_identity_from_task_input_v1(task_input)  # noqa: SLF001

    document = json.loads(operation.canonical_bytes)
    assert document["parent_started_boottime_ns"] == str(maximum - duration)
    assert document["parent_deadline_boottime_ns"] == str(maximum)
    assert operation.parent_deadline_boottime_ns == maximum


def test_process_operation_identity_maps_domain_rejection_to_launcher_failure() -> None:
    """launcher 边界把领域身份拒绝收口为既有稳定失败码。"""

    task_input = _direct_task_input_v1(ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING)
    invalid = replace(
        task_input,
        operation_deadline_boottime_ns=task_input.operation_deadline_boottime_ns + 1,
    )

    with pytest.raises(
        LocalLauncherFailure,
        match="^content_task_broker_operation_identity_invalid$",
    ):
        broker_process_adapter._operation_identity_from_task_input_v1(invalid)  # noqa: SLF001


@pytest.mark.parametrize(
    "capacity",
    [
        StorageCapacitySnapshotV1(90 * 1_073_741_824 - 1, 3_000_000),
        StorageCapacitySnapshotV1(100 * 1_073_741_824, 2_999_999),
        StorageCapacitySnapshotV1(None, None),
    ],
    ids=("bytes", "inodes", "unknown"),
)
def test_direct_import_capacity_rejection_has_no_parent_resource_side_effect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capacity: StorageCapacitySnapshotV1,
) -> None:
    """字节、inode 或未知容量在恢复 owner、broker、Docker 和运行目录之前拒绝。"""

    harness = _portable_direct_launch_harness_v1(
        tmp_path,
        monkeypatch,
        operation_kind=ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING,
    )
    monkeypatch.setattr(harness.engine, "_storage_capacity", MutableStorageCapacityV1(capacity))
    with pytest.raises(LocalLauncherFailure, match="knowledge_storage_new_import_paused"):
        harness.engine.launch_direct(harness.spec)
    assert harness.events == []
    assert list(harness.input_root.iterdir()) == []
    assert list(harness.engine._task_state_root.iterdir()) == []  # noqa: SLF001


@pytest.mark.parametrize("failure_mode", (None, "ack", "remove"), ids=("success", "ack-failure", "remove-failure"))
def test_direct_import_runtime_identity_and_broker_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str | None,
) -> None:
    """资料导入按 seal → ready → create/inspect → ACK → start 顺序运行并安全回收失败。"""

    harness = _portable_direct_launch_harness_v1(
        tmp_path,
        monkeypatch,
        operation_kind=ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING,
        ack_failure=failure_mode is not None,
        removal_failure=failure_mode == "remove",
    )
    if failure_mode is not None:
        expected_failure = (
            "content_task_broker_parent_ack_invalid" if failure_mode == "ack" else "broker_launch_result_unknown"
        )
        with pytest.raises(LocalLauncherFailure, match=expected_failure):
            harness.engine.launch_direct(harness.spec)
        expected_events = [
            "direct-ledger-record",
            "broker-seal-spawn",
            "broker-ready",
            "docker-create",
            "direct-ledger-id",
            "docker-inspect",
            "broker-ack",
            "parent-remove",
            "broker-close-reap",
        ]
        if failure_mode == "ack":
            expected_events.append("runtime-cleanup")
        assert harness.events == expected_events
        assert harness.network_events == [
            ("create", (("knowledge_data", "172.30.1.41"),)),
            ("connect", (("knowledge_data", "172.30.1.41"),)),
            ("inspect", (("knowledge_data", "172.30.1.41"),)),
        ]
        assert (harness.input_root / _OPERATION_REF).exists() is (failure_mode == "remove")
        assert any(harness.engine._task_state_root.iterdir()) is (failure_mode == "remove")  # noqa: SLF001
        assert harness.engine._direct_instances == {}  # noqa: SLF001
        return

    assert harness.engine.launch_direct(harness.spec) == "c" * 64
    runtime_path = harness.input_root / _OPERATION_REF / "document-processing-runtime-binding.json"
    runtime_binding = parse_document_processing_runtime_binding_v1(runtime_path.read_bytes())
    runtime_binding.require_task_input(harness.spec.task_input)
    assert (runtime_binding.classifier_identity_digest, runtime_binding.parser_identity_digest) == (
        _DIGEST_A,
        _DIGEST_B,
    )
    assert (
        runtime_path,
        "/run/lyraflock-kb/document-processing-runtime-binding.json",
        False,
    ) in harness.mounts
    assert runtime_path in harness.engine._direct_instances[_OPERATION_REF].runtime_files  # noqa: SLF001
    assert harness.engine._direct_instances[_OPERATION_REF].recovery_lock is not None  # noqa: SLF001
    assert harness.events == [
        "direct-ledger-record",
        "broker-seal-spawn",
        "broker-ready",
        "docker-create",
        "direct-ledger-id",
        "docker-inspect",
        "broker-ack",
        "docker-start",
    ]
    assert harness.network_events == [
        ("create", (("knowledge_data", "172.30.1.41"),)),
        ("connect", (("knowledge_data", "172.30.1.41"),)),
        ("inspect", (("knowledge_data", "172.30.1.41"),)),
    ]


@pytest.mark.parametrize("tampered", (False, True), ids=("sealed-readonly-and-cleanup", "changed-file-before-create"))
def test_direct_build_tokenizer_binding_is_sealed_and_in_recovery_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tampered: bool,
) -> None:
    """构建绑定与父任务/基线/profile一致；写后换绑必须在Docker前拒绝并收净账本。"""

    harness = _portable_direct_launch_harness_v1(
        tmp_path,
        monkeypatch,
        operation_kind=ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD,
    )
    filename = "embedding-tokenizer-binding.json"
    if tampered:
        monkeypatch.setattr(_task_files, "_read_owned_file_v1",
            lambda path, **_kwargs: b"{}" if path.name == filename else path.read_bytes(),
        )
        with pytest.raises(LocalLauncherFailure, match="tokenizer_runtime_identity_invalid"):
            harness.engine.launch_direct(harness.spec)
        assert "docker-create" not in harness.events
        assert not (harness.input_root / _OPERATION_REF).exists()
        assert not list(harness.engine._task_state_root.iterdir())  # noqa: SLF001
        return
    assert harness.engine.launch_direct(harness.spec) == "c" * 64
    path = harness.input_root / _OPERATION_REF / filename
    assert path.read_bytes() == tokenizer_runtime_binding_bytes_v1(
        _TOKENIZER_BINDING,
        task_input=harness.spec.task_input,
        worker_profile_digest=harness.spec.profile.producer_profile_digest,
    )
    assert (path, "/run/lyraflock-kb/embedding-tokenizer-binding.json", False) in harness.mounts
    instance = harness.engine._direct_instances[_OPERATION_REF]  # noqa: SLF001
    assert path in instance.runtime_files
    record = _records._parse_direct_recovery_record_v1(instance.recovery_record_path.read_bytes())  # noqa: SLF001
    assert filename in record.runtime_file_names
    harness.engine._cleanup_direct_runtime_v1(  # noqa: SLF001
        instance.runtime_directory,
        instance.runtime_files,
        remove_directory=True,
    )
    assert not path.exists() and not instance.runtime_directory.exists()
    assert instance.recovery_lock is not None
    instance.recovery_lock.close()


def test_direct_build_missing_tokenizer_identity_has_no_resource_side_effect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """构建缺少分词器身份时，在任何外部资源创建前拒绝。"""
    harness = _portable_direct_launch_harness_v1(
        tmp_path,
        monkeypatch,
        operation_kind=ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD,
    )
    monkeypatch.setattr(harness.engine, "_tokenizer_binding", None)
    with pytest.raises(LocalLauncherFailure, match="tokenizer_runtime_identity_unavailable"):
        harness.engine.launch_direct(harness.spec)
    assert harness.events == [] and list(harness.input_root.iterdir()) == []


def test_direct_import_keeps_owner_record_when_factory_fails_after_spawn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """factory 未移交 handle 且 broker 根仍 busy 时，不得退休唯一 direct 账本。"""

    harness = _portable_direct_launch_harness_v1(
        tmp_path,
        monkeypatch,
        operation_kind=ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING,
    )
    factory = harness.engine._content_task_broker_process_factory  # noqa: SLF001

    def fail_after_spawn(_task_input: ImportBuildWorkerInputV1) -> Never:
        raise LocalLauncherFailure("content_task_broker_cleanup_failed")

    def report_live_broker(*_args: object, **_deployment: object) -> Never:
        raise LocalLauncherFailure("content_task_broker_operation_busy")

    monkeypatch.setattr(factory, "start", fail_after_spawn)
    monkeypatch.setattr(
        task_engine_adapter,
        "reconcile_content_task_broker_operation_root_v1",
        report_live_broker,
    )

    with pytest.raises(LocalLauncherFailure, match="^content_task_broker_operation_busy$"):
        harness.engine.launch_direct(harness.spec)

    records = tuple(harness.engine._task_state_root.glob("direct-*.json"))  # noqa: SLF001
    assert len(records) == 1
    assert (
        _records._parse_direct_recovery_record_v1(  # noqa: SLF001
            records[0].read_bytes()
        ).operation_kind
        is ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING
    )


def test_valid_knowledge_build_never_starts_content_task_broker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """知识构建只启动父容器，不形成导入专属身份或 broker 子进程。"""

    harness = _portable_direct_launch_harness_v1(
        tmp_path,
        monkeypatch,
        operation_kind=ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD,
    )
    assert harness.engine.launch_direct(harness.spec) == "c" * 64
    assert all(not event.startswith("broker-") for event in harness.events)
    assert all(
        target != "/run/lyraflock-kb/document-processing-runtime-binding.json" for _, target, _ in harness.mounts
    )
    assert harness.engine._direct_instances[_OPERATION_REF].content_task_broker is None  # noqa: SLF001
    expected_networks = (
        ("knowledge_data", "172.30.1.40"),
        ("knowledge_embedding", "172.30.2.40"),
    )
    assert harness.network_events == [
        ("create", expected_networks),
        ("connect", expected_networks),
        ("inspect", expected_networks),
    ]


@pytest.mark.parametrize(
    ("operation_kind", "expected"),
    (
        (
            ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING,
            (
                "import-build-task.json",
                "version-baseline.json",
                "knowledge-service-endpoints.json",
                "document-processing-runtime-binding.json",
                "secret-postgres_import_build_service_credentials",
            ),
        ),
        (
            ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD,
            (
                "import-build-task.json",
                "version-baseline.json",
                "knowledge-service-endpoints.json",
                "embedding-tokenizer-binding.json",
                "secret-postgres_import_build_service_credentials",
                "secret-qdrant_writer_jwt",
            ),
        ),
    ),
)
def test_direct_runtime_file_names_are_derived_before_side_effects(
    operation_kind: ImportBuildOperationKindV1,
    expected: tuple[str, ...],
) -> None:
    """前置 owner 记录从已解析 profile 精确形成完整临时文件闭集。"""

    profiles = (
        _profiles.ResolvedSecretFileV1(  # noqa: SLF001
            secret_id="postgres_import_build_service_credentials",
            storage_class="host_static",
            host_path="/etc/lyraflock-kb/secrets/postgres_import_build_service_credentials",
            container_path="/run/secrets/postgres_import_build_service_credentials",
            format_code="libpq_uri_utf8_single_line",
            scope_field=None,
        ),
        _profiles.ResolvedSecretFileV1(  # noqa: SLF001
            secret_id="qdrant_writer_jwt",
            storage_class="operation_scoped_tmpfs",
            host_path="/run/lyraflock-kb/secrets/<operation_ref>/qdrant_writer_jwt",
            container_path="/run/secrets/qdrant_writer_jwt",
            format_code="jwt_compact_ascii",
            scope_field="operation_ref",
        ),
    )

    observed = task_engine_adapter._direct_runtime_file_names_v1(  # noqa: SLF001
        _direct_task_input_v1(operation_kind),
        _resolved_direct_profile_v1(consumed_secret_profiles=profiles),
    )

    assert observed == expected
    assert len(observed) == len(set(observed))
    assert all(Path(name).name == name for name in observed)


@pytest.mark.parametrize("malformed_stdout", ("", "short-container-id"))
def test_direct_create_malformed_id_recovers_unique_full_labels_and_removes_exact_container(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    malformed_stdout: str,
) -> None:
    """create 空/畸形响应只能按完整 labels 恢复唯一 ID，验证后删除。"""

    input_root = tmp_path / "task-input"
    input_root.mkdir()
    state_root = tmp_path / "task-state"
    state_root.mkdir()
    task_input = _direct_task_input_v1(ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING)
    profile = _direct_profile_v1(task_profile={"mounts": _DIRECT_SERVICE_MOUNTS})
    labels = direct_one_shot_server_labels_v1(task_input, profile=profile)
    spec = OneShotDirectHostLaunchSpecV1(
        profile=profile,
        task_input=task_input,
        dispatch_ticket="A" * 43,
        server_labels=labels,
    )
    commands: list[tuple[str, ...]] = []
    verified: list[tuple[str, tuple[tuple[str, str], ...]]] = []

    def run(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        commands.append(command)
        if command[1:3] == ("image", "inspect"):
            document = {
                "Architecture": "amd64",
                "Config": {"Volumes": None},
                "Id": _DIGEST_B,
                "Os": "linux",
                "RepoDigests": [_IMAGE_REFERENCE],
            }
            return subprocess.CompletedProcess(command, 0, json.dumps([document]), "")
        if command[1] == "create":
            return subprocess.CompletedProcess(command, 0, stdout=malformed_stdout, stderr="")
        if command[1:4] == ("ps", "--all", "--no-trunc"):
            stdout = "c" * 64 + "\n" if any(item.startswith("label=") for item in command) else ""
            return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")
        if command[1:3] == ("rm", "--force"):
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        raise AssertionError(command)

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference=_IMAGE_REFERENCE,
        project_image_manifest_digest=_DIGEST_A,
        document_processing_artifacts=_document_processing_artifacts_v1(),
        task_input_root=input_root.resolve(),
        task_state_root=state_root.resolve(),
        command_runner=run,
        import_package_ref_resolver=lambda *_args: _PACKAGE_REF,
        boottime_ns=lambda: 200,
        content_task_broker_process_factory=_BrokerProcessFactoryProbe(),
    )
    resolved = _resolved_direct_profile_v1()
    monkeypatch.setattr(engine._profile_resolver, "resolve", lambda _profile: resolved)
    monkeypatch.setattr(engine, "_preflight_resolved_v1", lambda *_args: None)
    monkeypatch.setattr(engine, "_require_direct_launch_scope_clear_v1", lambda *_args: None)
    monkeypatch.setattr(engine, "_direct_service_mounts_v1", lambda *_args: ())
    monkeypatch.setattr(engine, "_prepare_direct_storage_v1", lambda *_args: None)
    monkeypatch.setattr(engine, "_current_process_identity_v1", lambda: (1234, 5678))
    monkeypatch.setattr(
        engine,
        "_verify_created_v1",
        lambda container_id, _spec, _resolved, _mounts, *, expected_network_addresses=None: verified.append(
            (container_id, tuple(expected_network_addresses or ()))
        ),
    )
    monkeypatch.setattr(task_engine_adapter, "_read_boot_id_v1", lambda _path: task_input.host_boot_id)
    monkeypatch.setattr(_task_files, "_mkdir_exact_v1", _portable_mkdir_exact_v1)
    monkeypatch.setattr(_task_files, "_write_create_new_v1", _portable_write_create_new_v1)
    _install_portable_direct_recovery_io_v1(monkeypatch, _portable_write_create_new_v1)
    monkeypatch.setattr(_task_files, "_verify_root_anchored_mount_source_v1", lambda _path, **_deployment: None)
    monkeypatch.setattr(
        task_engine_adapter,
        "reconcile_content_task_broker_operation_root_v1",
        lambda *_args, **_deployment: None,
    )
    monkeypatch.setattr(_task_files, "_read_owned_file_v1",
        lambda path, **_kwargs: path.read_bytes(),
    )
    monkeypatch.setattr(os, "O_CLOEXEC", 0, raising=False)
    monkeypatch.setattr(os, "fchmod", lambda *_args: None, raising=False)
    monkeypatch.setattr(os, "chown", lambda *_args: None, raising=False)
    monkeypatch.setattr(task_engine_adapter, "_require_secret_file_v1", lambda *_args, **_kwargs: None)

    with pytest.raises(LocalLauncherFailure, match="broker_launch_result_unknown"):
        engine.launch_direct(spec)

    recovery_query = next(command for command in commands if any(item.startswith("label=") for item in command))
    assert {
        item.removeprefix("label=").split("=", 1)[0] for item in recovery_query if item.startswith("label=")
    } == DIRECT_ONE_SHOT_SERVER_LABEL_FIELDS_V1
    assert verified == [("c" * 64, (("knowledge_data", "172.30.1.41"),))]
    assert (str(engine._docker), "rm", "--force", "--volumes", "c" * 64) in commands  # noqa: SLF001
    assert not (input_root / _OPERATION_REF).exists()
    assert engine._direct_instances == {}  # noqa: SLF001


def test_direct_create_unknown_preserves_published_id_when_broker_cleanup_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """create 未知时先持久化恢复 ID；broker 后置失败保留全部证据供启动重放。"""

    harness = _portable_direct_launch_harness_v1(
        tmp_path,
        monkeypatch,
        operation_kind=ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING,
    )
    engine = harness.engine
    state_root = engine._task_state_root  # noqa: SLF001
    broker_root = tmp_path / "content-task-broker"
    broker_root.mkdir(mode=0o700)
    engine._content_task_broker_root = broker_root.resolve()  # noqa: SLF001
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    factory = cast(_BrokerProcessFactoryProbe, engine._content_task_broker_process_factory)  # noqa: SLF001
    factory.runtime_root = broker_root.resolve()
    original_start = factory.start
    broker_record = broker_root / _OPERATION_REF / "operation-identity.json"

    def start_then_leave_broker_debt(task_input: ImportBuildWorkerInputV1) -> _BrokerProcessProbe:
        handle = original_start(task_input)
        handle.operation_directory.mkdir(mode=0o700)
        broker_record.write_bytes(b"preserve-broker")
        handle.close_failure = True
        return handle

    monkeypatch.setattr(factory, "start", start_then_leave_broker_debt)
    container_exists = True
    create_attempted = False

    def run_create_unknown(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        nonlocal create_attempted
        command = tuple(arguments)
        if command[1] == "create":
            create_attempted = True
            harness.events.append("docker-create-unknown")
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        if command[1] == "ps":
            has_exact_id = any(item == "id=" + "c" * 64 for item in command)
            has_exact_labels = f"label=operation_ref={_OPERATION_REF}" in command
            stdout = (
                "c" * 64 + "\n"
                if create_attempted and container_exists and has_exact_labels and not has_exact_id
                else ""
            )
            return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")
        raise AssertionError(command)

    monkeypatch.setattr(engine, "_run", run_create_unknown)

    def remove_parent(container_id: str) -> bool:
        nonlocal container_exists
        assert container_id == "c" * 64
        harness.events.append("parent-remove")
        container_exists = False
        return True

    monkeypatch.setattr(engine, "_remove_container_and_require_absent_v1", remove_parent)

    def publish_direct_record(
        path: Path, payload: bytes, **_deployment: object
    ) -> _task_files.OwnedFileDescriptorV1:  # noqa: SLF001
        _portable_write_create_new_v1(path, payload, 0o400)
        harness.events.append("direct-ledger-record")
        return _task_files.OwnedFileDescriptorV1(os.open(os.devnull, os.O_RDONLY))  # noqa: SLF001

    monkeypatch.setattr(_task_files, "_publish_locked_direct_recovery_record_v1",
        publish_direct_record,
    )
    monkeypatch.setattr(_task_files, "_read_root_file_v1", lambda path, *_args, **_deployment: path.read_bytes()
    )

    with pytest.raises(LocalLauncherFailure, match="^content_task_broker_cleanup_failed$"):
        engine.launch_direct(harness.spec)

    direct_record = state_root / f"direct-{_OPERATION_REF}.json"
    container_id_path = state_root / f"direct-{_OPERATION_REF}.container-id"
    runtime_directory = harness.input_root / _OPERATION_REF
    runtime_snapshot = {path.name: path.read_bytes() for path in runtime_directory.iterdir()}
    assert container_id_path.read_bytes() == ("c" * 64 + "\n").encode("ascii")
    assert direct_record.is_file()
    assert broker_record.read_bytes() == b"preserve-broker"
    recovery_record = _records._parse_direct_recovery_record_v1(  # noqa: SLF001
        direct_record.read_bytes()
    )
    assert set(runtime_snapshot) == set(recovery_record.runtime_file_names)
    assert harness.events.index("direct-ledger-id") < harness.events.index("parent-remove")
    assert harness.events.index("parent-remove") < harness.events.index("broker-close-reap")

    def open_dead_owner(
        path: Path, **_deployment: object
    ) -> tuple[bytes, _task_files.OwnedFileDescriptorV1, bool]:  # noqa: SLF001
        assert path == direct_record
        return (
            path.read_bytes(),
            _task_files.OwnedFileDescriptorV1(os.open(os.devnull, os.O_RDONLY)),  # noqa: SLF001
            True,
        )

    def finish_broker_cleanup(*_args: object, **_deployment: object) -> None:
        broker_record.unlink()
        broker_record.parent.rmdir()

    monkeypatch.setattr(_task_files, "_open_direct_recovery_record_v1", open_dead_owner)
    monkeypatch.setattr(
        task_engine_adapter,
        "reconcile_content_task_broker_operation_root_v1",
        finish_broker_cleanup,
    )

    PosixDockerOneShotHostTaskEngineV1._reconcile_direct_orphans_v1(engine)  # noqa: SLF001

    assert not direct_record.exists()
    assert not container_id_path.exists()
    assert not runtime_directory.exists()
    assert not broker_record.parent.exists()


def test_direct_sidecar_publish_failure_keeps_container_for_startup_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """create 已返回完整 ID 但 sidecar 未发布时不得删除；重启按 labels 恢复后再删。"""

    harness = _portable_direct_launch_harness_v1(
        tmp_path,
        monkeypatch,
        operation_kind=ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING,
    )
    engine = harness.engine
    state_root = engine._task_state_root  # noqa: SLF001
    direct_record = state_root / f"direct-{_OPERATION_REF}.json"
    container_id_path = state_root / f"direct-{_OPERATION_REF}.container-id"
    broker_root = tmp_path / "content-task-broker-sidecar"
    broker_root.mkdir(mode=0o700)
    engine._content_task_broker_root = broker_root.resolve()  # noqa: SLF001
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    factory = cast(_BrokerProcessFactoryProbe, engine._content_task_broker_process_factory)  # noqa: SLF001
    factory.runtime_root = broker_root.resolve()
    original_start = factory.start
    broker_record = broker_root / _OPERATION_REF / "operation-identity.json"

    def start_with_broker_record(task_input: ImportBuildWorkerInputV1) -> _BrokerProcessProbe:
        handle = original_start(task_input)
        handle.operation_directory.mkdir(mode=0o700)
        broker_record.write_bytes(b"preserve-broker")
        return handle

    monkeypatch.setattr(factory, "start", start_with_broker_record)
    container_exists = True
    create_attempted = False

    def run(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        nonlocal create_attempted
        command = tuple(arguments)
        if command[1] == "create":
            create_attempted = True
            harness.events.append("docker-create")
            return subprocess.CompletedProcess(command, 0, stdout="c" * 64, stderr="")
        if command[1] == "ps":
            stdout = "c" * 64 + "\n" if create_attempted and container_exists else ""
            return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")
        if command[1] == "inspect":
            document = {
                "Id": "c" * 64,
                "Config": {
                    "Image": _IMAGE_REFERENCE,
                    "Labels": dict(harness.spec.server_labels),
                },
            }
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps([document]), stderr="")
        raise AssertionError(command)

    monkeypatch.setattr(engine, "_run", run)

    def remove_parent(container_id: str) -> bool:
        nonlocal container_exists
        assert container_id == "c" * 64
        harness.events.append("parent-remove")
        container_exists = False
        return True

    monkeypatch.setattr(engine, "_remove_container_and_require_absent_v1", remove_parent)
    require_bound_sidecar = engine._require_bound_direct_recovery_container_id_v1  # noqa: SLF001

    def require_bound_sidecar_and_record(path: Path, container_id: str, **_deployment: object) -> None:
        try:
            require_bound_sidecar(path, container_id)
        except LocalLauncherFailure:
            harness.events.append("sidecar-proof-unavailable")
            raise
        harness.events.append("sidecar-readback")

    monkeypatch.setattr(
        engine,
        "_require_bound_direct_recovery_container_id_v1",
        require_bound_sidecar_and_record,
    )

    def publish_direct_record(
        path: Path, payload: bytes, **_deployment: object
    ) -> _task_files.OwnedFileDescriptorV1:  # noqa: SLF001
        _portable_write_create_new_v1(path, payload, 0o400)
        return _task_files.OwnedFileDescriptorV1(os.open(os.devnull, os.O_RDONLY))  # noqa: SLF001

    monkeypatch.setattr(_task_files, "_publish_locked_direct_recovery_record_v1",
        publish_direct_record,
    )
    sidecar_publish_attempts = 0

    def publish_sidecar(path: Path, payload: bytes, mode: int, **_deployment: object) -> None:
        nonlocal sidecar_publish_attempts
        assert path == container_id_path
        sidecar_publish_attempts += 1
        if sidecar_publish_attempts == 1:
            harness.events.append("sidecar-publish-failed")
            raise OSError("injected sidecar publish failure before final name")
        _portable_write_create_new_v1(path, payload, mode)
        harness.events.append("sidecar-published")

    monkeypatch.setattr(_task_files, "_publish_create_new_v1", publish_sidecar)

    with pytest.raises(LocalLauncherFailure, match="^broker_launch_result_unknown$"):
        engine.launch_direct(harness.spec)

    runtime_directory = harness.input_root / _OPERATION_REF
    runtime_snapshot = {path.name: path.read_bytes() for path in runtime_directory.iterdir()}
    recovery_record = _records._parse_direct_recovery_record_v1(  # noqa: SLF001
        direct_record.read_bytes()
    )
    assert set(runtime_snapshot) == set(recovery_record.runtime_file_names)
    assert broker_record.read_bytes() == b"preserve-broker"
    assert not container_id_path.exists()
    assert container_exists is True
    assert "parent-remove" not in harness.events

    def open_dead_owner(
        path: Path, **_deployment: object
    ) -> tuple[bytes, _task_files.OwnedFileDescriptorV1, bool]:  # noqa: SLF001
        assert path == direct_record
        return (
            path.read_bytes(),
            _task_files.OwnedFileDescriptorV1(os.open(os.devnull, os.O_RDONLY)),  # noqa: SLF001
            True,
        )

    def finish_broker_cleanup(*_args: object, **_deployment: object) -> None:
        broker_record.unlink()
        broker_record.parent.rmdir()

    monkeypatch.setattr(_task_files, "_open_direct_recovery_record_v1", open_dead_owner)
    monkeypatch.setattr(
        task_engine_adapter,
        "reconcile_content_task_broker_operation_root_v1",
        finish_broker_cleanup,
    )

    PosixDockerOneShotHostTaskEngineV1._reconcile_direct_orphans_v1(engine)  # noqa: SLF001

    assert harness.events.index("sidecar-published") < harness.events.index("sidecar-readback")
    assert harness.events.index("sidecar-readback") < harness.events.index("parent-remove")
    assert not runtime_directory.exists()
    assert not broker_record.parent.exists()
    assert not direct_record.exists()
    assert not container_id_path.exists()


@pytest.mark.parametrize("identity_fault", (None, "image", "artifact"))
def test_direct_reconcile_removes_dead_owner_by_frozen_labels_and_full_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    identity_fault: str | None,
) -> None:
    """跨 boot 分别匹配镜像和制品身份，任一换绑均保留原容器与账本。"""

    input_root = tmp_path / "task-input"
    state_root = tmp_path / "task-state"
    proc_root = tmp_path / "proc"
    input_root.mkdir()
    state_root.mkdir(mode=0o700)
    proc_root.mkdir()
    runtime_directory = input_root / _OPERATION_REF
    runtime_directory.mkdir()
    runtime_file = runtime_directory / "import-build-task.json"
    runtime_file.write_bytes(b"sealed")
    task_input = _direct_task_input_v1(ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD)
    profile = replace(
        _direct_profile_v1(task_profile={"mounts": _DIRECT_SERVICE_MOUNTS}),
        producer_artifact_digest=_DIGEST_B,
    )
    labels = direct_one_shot_server_labels_v1(task_input, profile=profile)
    record = _records.DirectRecoveryRecordV1(  # noqa: SLF001
        operation_ref=_OPERATION_REF,
        launcher_invocation_ref=_INVOCATION_REF,
        host_boot_id=task_input.host_boot_id,
        owner_pid=4321,
        owner_starttime_ticks=777,
        image_reference=_IMAGE_REFERENCE,
        operation_kind=task_input.operation_kind,
        server_labels=labels,
        runtime_file_names=(runtime_file.name,),
    )
    record_path = state_root / f"direct-{_OPERATION_REF}.json"
    container_id_path = state_root / f"direct-{_OPERATION_REF}.container-id"
    real_posix_lock = os.name == "posix" and os.geteuid() == 0
    if real_posix_lock:
        owner = _task_files._publish_locked_direct_recovery_record_v1(  # noqa: SLF001
            record_path,
            record.canonical_bytes,
        )
        _task_files._publish_create_new_v1(  # noqa: SLF001
            container_id_path,
            ("c" * 64 + "\n").encode(),
            0o400,
        )
        owner.close()
    else:
        _portable_write_create_new_v1(record_path, record.canonical_bytes, 0o400)
        _portable_write_create_new_v1(container_id_path, ("c" * 64 + "\n").encode(), 0o400)
        _install_portable_direct_recovery_io_v1(monkeypatch, _portable_write_create_new_v1)
    removed = False
    commands: list[tuple[str, ...]] = []

    def run(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        nonlocal removed
        command = tuple(arguments)
        commands.append(command)
        if command[1] == "inspect":
            observed_labels = dict(labels)
            if identity_fault == "artifact":
                observed_labels["producer_artifact_digest"] = _DIGEST_A
            document = {
                "Id": "c" * 64,
                "Config": {
                    "Image": "example.invalid/worker@" + _DIGEST_B if identity_fault == "image" else _IMAGE_REFERENCE,
                    "Labels": observed_labels,
                },
            }
            return subprocess.CompletedProcess(command, 0, json.dumps([document]), "")
        if command[1:3] == ("rm", "--force"):
            removed = True
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[1] == "ps":
            stdout = "" if removed else "c" * 64 + "\n"
            return subprocess.CompletedProcess(command, 0, stdout, "")
        raise AssertionError(command)

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference=_IMAGE_REFERENCE,
        project_image_manifest_digest=_DIGEST_A,
        task_input_root=input_root.resolve(),
        task_state_root=state_root.resolve(),
        proc_root=proc_root.resolve(),
        command_runner=run,
    )
    monkeypatch.setattr(
        task_engine_adapter,
        "_read_boot_id_v1",
        lambda _path: "12345678-1234-4234-8234-123456789abd",
    )
    monkeypatch.setattr(_task_files, "_read_root_file_v1", lambda path, *_args, **_deployment: path.read_bytes()
    )
    monkeypatch.setattr(os, "O_CLOEXEC", 0, raising=False)
    competing_descriptors: list[int] = []
    publications: list[str] = []

    def recover_publication(selected: _records.DirectRecoveryRecordV1) -> None:  # noqa: SLF001
        assert selected == record and removed and runtime_file.exists()
        publications.append(selected.operation_ref)

    monkeypatch.setattr(engine, "_recover_direct_publication_v1", recover_publication)
    if real_posix_lock:
        cleanup_record = engine._cleanup_direct_recovery_record_v1  # noqa: SLF001

        def cleanup_while_locked(selected_record: Path, selected_container_id: Path, **_deployment: object) -> None:
            competitor = os.open(selected_record, os.O_RDONLY | os.O_CLOEXEC)
            assert not _task_files._try_lock_descriptor_v1(competitor)  # noqa: SLF001
            cleanup_record(selected_record, selected_container_id)
            assert not _task_files._try_lock_descriptor_v1(competitor)  # noqa: SLF001
            competing_descriptors.append(competitor)

        monkeypatch.setattr(engine, "_cleanup_direct_recovery_record_v1", cleanup_while_locked)

    if identity_fault is not None:
        with pytest.raises(LocalLauncherFailure, match="broker_reconcile_identity_ambiguous"):
            engine._reconcile_direct_orphans_v1()  # noqa: SLF001
        assert not removed
        assert runtime_file.read_bytes() == b"sealed"
        assert record_path.read_bytes() == record.canonical_bytes
        assert container_id_path.read_text().strip() == "c" * 64
        return

    engine._reconcile_direct_orphans_v1()  # noqa: SLF001

    assert publications == [_OPERATION_REF]
    for descriptor in competing_descriptors:
        assert _task_files._try_lock_descriptor_v1(descriptor)  # noqa: SLF001
        os.close(descriptor)

    assert (str(engine._docker), "rm", "--force", "--volumes", "c" * 64) in commands  # noqa: SLF001
    assert all("--name" not in command for command in commands)
    assert not runtime_directory.exists()
    assert not record_path.exists()
    assert not container_id_path.exists()


def test_direct_reconcile_preserves_all_records_when_create_outcome_is_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """死亡 owner 无 ID sidecar 且精确 labels 空清单时不能把 create 未知误判为 absent。"""

    input_root = tmp_path / "task-input"
    state_root = tmp_path / "task-state"
    broker_root = tmp_path / "content-task-broker"
    proc_root = tmp_path / "proc"
    for root in (input_root, state_root, broker_root, proc_root):
        root.mkdir(mode=0o700)
    runtime_directory = input_root / _OPERATION_REF
    runtime_directory.mkdir(mode=0o700)
    runtime_files = (
        runtime_directory / "import-build-task.json",
        runtime_directory / "document-processing-runtime-binding.json",
    )
    for path in runtime_files:
        path.write_bytes(b"preserve-runtime")
    broker_directory = broker_root / _OPERATION_REF
    broker_directory.mkdir(mode=0o700)
    broker_record = broker_directory / "operation-identity.json"
    broker_record.write_bytes(b"preserve-broker")

    task_input = _direct_task_input_v1(ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING)
    profile = _direct_profile_v1(task_profile={"mounts": _DIRECT_SERVICE_MOUNTS})
    record = _records.DirectRecoveryRecordV1(  # noqa: SLF001
        operation_ref=_OPERATION_REF,
        launcher_invocation_ref=_INVOCATION_REF,
        host_boot_id=task_input.host_boot_id,
        owner_pid=4321,
        owner_starttime_ticks=777,
        image_reference=_IMAGE_REFERENCE,
        operation_kind=task_input.operation_kind,
        server_labels=direct_one_shot_server_labels_v1(task_input, profile=profile),
        runtime_file_names=tuple(path.name for path in runtime_files),
    )
    direct_record = state_root / f"direct-{_OPERATION_REF}.json"
    direct_record.write_bytes(record.canonical_bytes)
    container_id_sidecar = state_root / f"direct-{_OPERATION_REF}.container-id"
    recovery_descriptor, peer_descriptor = os.pipe()
    docker_calls: list[tuple[str, ...]] = []

    def empty_label_query(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        docker_calls.append(command)
        if command[1] != "ps":
            raise AssertionError(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference=_IMAGE_REFERENCE,
        project_image_manifest_digest=_DIGEST_A,
        task_input_root=input_root.resolve(),
        task_state_root=state_root.resolve(),
        content_task_broker_root=broker_root.resolve(),
        proc_root=proc_root.resolve(),
        command_runner=empty_label_query,
    )
    monkeypatch.setattr(task_engine_adapter, "_read_boot_id_v1", lambda _path: task_input.host_boot_id)

    def open_dead_owner(
        path: Path, **_deployment: object
    ) -> tuple[bytes, _task_files.OwnedFileDescriptorV1, bool]:  # noqa: SLF001
        assert path == direct_record
        return (
            record.canonical_bytes,
            _task_files.OwnedFileDescriptorV1(recovery_descriptor),  # noqa: SLF001
            True,
        )

    monkeypatch.setattr(_task_files, "_open_direct_recovery_record_v1",
        open_dead_owner,
    )

    try:
        with pytest.raises(LocalLauncherFailure, match="broker_reconcile_identity_ambiguous"):
            engine._reconcile_direct_orphans_v1()  # noqa: SLF001
    finally:
        os.close(peer_descriptor)

    assert len(docker_calls) == 1 and docker_calls[0][1] == "ps"
    assert not container_id_sidecar.exists()
    assert direct_record.read_bytes() == record.canonical_bytes
    assert broker_record.read_bytes() == b"preserve-broker"
    assert tuple(path.read_bytes() for path in runtime_files) == (b"preserve-runtime", b"preserve-runtime")


@pytest.mark.parametrize("failure_stage", ("publication", "runtime-cleanup"))
def test_direct_reconcile_persists_recovered_id_until_retry_finishes_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str,
) -> None:
    """无 sidecar 的唯一候选先发布完整 ID；后置失败后按 absent 事实幂等收尾。"""

    input_root = tmp_path / "task-input"
    state_root = tmp_path / "task-state"
    proc_root = tmp_path / "proc"
    for root in (input_root, state_root, proc_root):
        root.mkdir(mode=0o700)
    runtime_directory = input_root / _OPERATION_REF
    runtime_directory.mkdir(mode=0o700)
    runtime_file = runtime_directory / "import-build-task.json"
    runtime_file.write_bytes(b"preserve-runtime")
    task_input = _direct_task_input_v1(ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD)
    profile = _direct_profile_v1(task_profile={"mounts": _DIRECT_SERVICE_MOUNTS})
    labels = direct_one_shot_server_labels_v1(task_input, profile=profile)
    record = _records.DirectRecoveryRecordV1(  # noqa: SLF001
        operation_ref=_OPERATION_REF,
        launcher_invocation_ref=_INVOCATION_REF,
        host_boot_id=task_input.host_boot_id,
        owner_pid=4321,
        owner_starttime_ticks=777,
        image_reference=_IMAGE_REFERENCE,
        operation_kind=task_input.operation_kind,
        server_labels=labels,
        runtime_file_names=(runtime_file.name,),
    )
    direct_record = state_root / f"direct-{_OPERATION_REF}.json"
    direct_record.write_bytes(record.canonical_bytes)
    container_id_path = state_root / f"direct-{_OPERATION_REF}.container-id"
    events: list[str] = []
    container_exists = True

    def run(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        nonlocal container_exists
        command = tuple(arguments)
        if command[1] == "ps":
            has_exact_id = any(item == "id=" + "c" * 64 for item in command)
            stdout = "c" * 64 + "\n" if container_exists else ""
            events.append("exact-absence-read" if has_exact_id else "label-candidate-read")
            return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")
        if command[1] == "inspect":
            document = {"Id": "c" * 64, "Config": {"Image": _IMAGE_REFERENCE, "Labels": dict(labels)}}
            return subprocess.CompletedProcess(command, 0, json.dumps([document]), "")
        if command[1:3] == ("rm", "--force"):
            events.append("container-remove")
            returncode = 0 if container_exists else 1
            container_exists = False
            return subprocess.CompletedProcess(command, returncode, "", "" if returncode == 0 else "not found")
        raise AssertionError(command)

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference=_IMAGE_REFERENCE,
        project_image_manifest_digest=_DIGEST_A,
        task_input_root=input_root.resolve(),
        task_state_root=state_root.resolve(),
        proc_root=proc_root.resolve(),
        command_runner=run,
    )
    _install_portable_direct_recovery_io_v1(monkeypatch, _portable_write_create_new_v1)
    monkeypatch.setattr(task_engine_adapter, "_read_boot_id_v1", lambda _path: task_input.host_boot_id)
    monkeypatch.setattr(_task_files, "_read_root_file_v1", lambda path, *_args, **_deployment: path.read_bytes()
    )

    def open_dead_owner(
        path: Path, **_deployment: object
    ) -> tuple[bytes, _task_files.OwnedFileDescriptorV1, bool]:  # noqa: SLF001
        assert path == direct_record
        return (
            record.canonical_bytes,
            _task_files.OwnedFileDescriptorV1(os.open(os.devnull, os.O_RDONLY)),  # noqa: SLF001
            True,
        )

    monkeypatch.setattr(_task_files, "_open_direct_recovery_record_v1", open_dead_owner)

    def publish_sidecar(path: Path, payload: bytes, mode: int, **_deployment: object) -> None:
        assert path == container_id_path
        events.append("container-id-published")
        _portable_write_create_new_v1(path, payload, mode)

    monkeypatch.setattr(_task_files, "_publish_create_new_v1", publish_sidecar)
    cleanup_calls = 0
    publication_calls = 0
    real_cleanup = engine._cleanup_direct_runtime_v1  # noqa: SLF001

    def recover_publication(selected: _records.DirectRecoveryRecordV1) -> None:  # noqa: SLF001
        nonlocal publication_calls
        publication_calls += 1
        assert selected == record and not container_exists and runtime_file.exists()
        events.append("publication")
        if failure_stage == "publication" and publication_calls == 1:
            events.append("publication-failed")
            raise LocalLauncherFailure("canonical_publication_unverified")

    monkeypatch.setattr(engine, "_recover_direct_publication_v1", recover_publication)

    def fail_first_cleanup(
        directory: Path, files: tuple[Path, ...], *, remove_directory: bool, **_deployment: object
    ) -> None:
        nonlocal cleanup_calls
        cleanup_calls += 1
        if failure_stage == "runtime-cleanup" and cleanup_calls == 1:
            events.append("runtime-cleanup-failed")
            raise LocalLauncherFailure("broker_runtime_cleanup_failed")
        real_cleanup(directory, files, remove_directory=remove_directory)

    monkeypatch.setattr(engine, "_cleanup_direct_runtime_v1", fail_first_cleanup)

    failure = "canonical_publication_unverified" if failure_stage == "publication" else "broker_runtime_cleanup_failed"
    with pytest.raises(LocalLauncherFailure, match="^" + failure + "$"):
        engine._reconcile_direct_orphans_v1()  # noqa: SLF001

    assert events.index("container-id-published") < events.index("container-remove")
    assert events.index("container-remove") < events.index(failure_stage + "-failed")
    assert events.index("publication") < events.index(failure_stage + "-failed")
    assert container_id_path.read_bytes() == ("c" * 64 + "\n").encode("ascii")
    assert direct_record.read_bytes() == record.canonical_bytes
    assert runtime_file.read_bytes() == b"preserve-runtime"

    engine._reconcile_direct_orphans_v1()  # noqa: SLF001

    assert events.count("exact-absence-read") >= 2
    assert not runtime_directory.exists()
    assert not direct_record.exists()
    assert not container_id_path.exists()


@pytest.mark.parametrize("input_changed", (False, True))
def test_direct_recovery_reads_original_file_with_actual_worker_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, input_changed: bool,
) -> None:
    """新制品可接续原输入，实际文件名及 UID/GID 共用；字节换绑仍拒绝。"""
    from knowledge_base.adapters.execution.linux_launcher_proofs import CandidateLockedOneShotProducerRegistryV1

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF, version_baseline=_VERSION_BASELINE,
        project_image_reference=_IMAGE_REFERENCE, project_image_manifest_digest=_DIGEST_A,
        task_input_root=tmp_path.resolve(),
    )
    original = _direct_task_input_v1(ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD)
    old_profile = _direct_profile_v1(task_profile={"mounts": _DIRECT_SERVICE_MOUNTS})
    labels = direct_one_shot_server_labels_v1(original, profile=old_profile)
    current_profile = replace(old_profile, producer_artifact_digest=_DIGEST_B)
    resolved = replace(_resolved_profile_v1(), uid=10020, gid=10029)
    path = tmp_path / _OPERATION_REF / Path(task_engine_adapter._DIRECT_INPUT_TARGET).name  # noqa: SLF001
    path.parent.mkdir()
    path.write_bytes(original.canonical_bytes)
    monkeypatch.setattr(CandidateLockedOneShotProducerRegistryV1, "resolve", lambda *_a, **_k: current_profile)
    monkeypatch.setattr(
        engine._profile_resolver, "resolve", lambda selected: resolved if selected == current_profile else None,
    )

    def read(selected: Path, **identity: object) -> bytes:
        assert selected == path
        assert (identity["owner_uid"], identity["owner_gid"], identity["mode"]) == (10020, 10029, 0o400)
        return selected.read_bytes()

    monkeypatch.setattr(_task_files, "_read_owned_file_v1", read)
    if input_changed:
        path.write_bytes(replace(original, preclaim_boottime_ns=original.preclaim_boottime_ns + 1).canonical_bytes)
        with pytest.raises(LocalLauncherFailure, match="broker_reconcile_identity_ambiguous"):
            engine._read_direct_recovery_input_v1(labels)  # noqa: SLF001
    else:
        recovered, worker = engine._read_direct_recovery_input_v1(labels)  # noqa: SLF001
        assert recovered == original and worker == resolved


@pytest.mark.parametrize("materialized", (False, True))
def test_direct_publication_recovery_seals_only_original_existing_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, materialized: bool,
) -> None:
    """恢复只封存原尝试的现有字节；不连接数据库或替代后续版本采用。"""
    from knowledge_base.adapters.filesystem import canonical_evidence

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF, version_baseline=_VERSION_BASELINE,
        project_image_reference=_IMAGE_REFERENCE, project_image_manifest_digest=_DIGEST_A,
    )
    original = _direct_task_input_v1(ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD)
    # 负向类型测试：该 helper 固定生成知识构建 authority binding，显式收窄用于构造恢复篡改场景。
    binding = cast(KnowledgeBuildIdentityContextBindingV1, original.authority_binding)
    profile = _direct_profile_v1(task_profile={"mounts": _DIRECT_SERVICE_MOUNTS})
    record = _records.DirectRecoveryRecordV1(  # noqa: SLF001
        operation_ref=_OPERATION_REF, launcher_invocation_ref=_INVOCATION_REF, host_boot_id=original.host_boot_id,
        owner_pid=4321, owner_starttime_ticks=777, image_reference=_IMAGE_REFERENCE,
        operation_kind=original.operation_kind,
        server_labels=direct_one_shot_server_labels_v1(original, profile=profile),
        runtime_file_names=(Path(task_engine_adapter._DIRECT_INPUT_TARGET).name,),  # noqa: SLF001
    )
    resolved = replace(_resolved_profile_v1(), uid=10020, gid=10029)
    monkeypatch.setattr(engine, "_read_direct_recovery_input_v1", lambda _labels: (original, resolved))
    actual_path = tmp_path if materialized else tmp_path / "not-created"
    monkeypatch.setattr(type(engine._deployment_paths), "host_path", lambda _self, _path: actual_path)  # noqa: SLF001
    publications: list[dict[str, object]] = []
    monkeypatch.setattr(
        canonical_evidence, "publish_canonical_evidence_v1", lambda **values: publications.append(values),
    )
    engine._recover_direct_publication_v1(record)  # noqa: SLF001
    assert len(publications) == (1 if materialized else 0)
    if publications:
        assert publications[0]["binding"] == binding
        assert publications[0]["worker_owner"] == (10020, 10029)


@pytest.mark.parametrize(
    ("recovery_kind", "owner_name", "sidecar_name"),
    (
        (
            "direct",
            f"direct-{_OPERATION_REF}.json",
            f"direct-{_OPERATION_REF}.container-id",
        ),
        ("producer", f"{_OUTBOX_REF}.json", f"{_OUTBOX_REF}.container-id"),
        (
            "observer",
            "authoritative-observer-" + "a" * 32 + ".json",
            "authoritative-observer-" + "a" * 32 + ".container-id",
        ),
    ),
    ids=("direct", "producer", "observer"),
)
def test_recovery_owner_retirement_is_owner_first_with_each_directory_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recovery_kind: str,
    owner_name: str,
    sidecar_name: str,
) -> None:
    """各类 owner 均先退休并同步目录，之后才允许删除 full-ID sidecar。"""

    state_root = tmp_path / "task-state"
    state_root.mkdir(mode=0o700)
    owner = state_root / owner_name
    sidecar = state_root / sidecar_name
    owner.write_bytes(b"owner")
    sidecar.write_bytes(("c" * 64 + "\n").encode("ascii"))
    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference=_IMAGE_REFERENCE,
        project_image_manifest_digest=_DIGEST_A,
        task_input_root=(tmp_path / "task-input").resolve(),
        task_state_root=state_root.resolve(),
    )
    events: list[tuple[str, Path]] = []
    parent_identity = state_root.stat()
    unlink_at, sync_descriptor = os.unlink, os.fsync

    def track_unlink_at(leaf: str, *, dir_fd: int) -> None:
        if os.name == "posix":
            assert os.path.samestat(parent_identity, os.fstat(dir_fd))
        path = state_root / leaf
        if path == owner:
            events.append(("owner-unlink", path))
        elif path == sidecar:
            events.append(("sidecar-unlink", path))
        unlink_at(leaf, dir_fd=dir_fd)

    def track_descriptor_sync(descriptor: int) -> None:
        if os.name == "posix":
            assert os.path.samestat(parent_identity, os.fstat(descriptor))
        events.append(("directory-fsync", state_root))
        sync_descriptor(descriptor)

    monkeypatch.setattr(os, "unlink", track_unlink_at)
    monkeypatch.setattr(os, "fsync", track_descriptor_sync)

    if recovery_kind == "direct":
        engine._cleanup_direct_recovery_record_v1(owner, sidecar)  # noqa: SLF001
    elif recovery_kind == "producer":
        engine._cleanup_producer_recovery_owner_v1(_OUTBOX_REF)  # noqa: SLF001
    else:
        _task_files._retire_owner_then_sidecar_v1(owner, sidecar)  # noqa: SLF001

    assert events == [
        ("owner-unlink", owner),
        ("directory-fsync", state_root),
        ("sidecar-unlink", sidecar),
        ("directory-fsync", state_root),
    ]
    assert not owner.exists()
    assert not sidecar.exists()


@pytest.mark.parametrize(
    ("sidecar_name", "has_recordless_direct_candidate"),
    (
        (f"direct-{_OPERATION_REF}.container-id", False),
        (f"{_OUTBOX_REF}.container-id", False),
        ("authoritative-observer-" + "a" * 32 + ".container-id", False),
        (f"{_OUTBOX_REF}.container-id", True),
        ("authoritative-observer-" + "a" * 32 + ".container-id", True),
    ),
    ids=(
        "direct",
        "producer",
        "observer",
        "producer-with-recordless-direct",
        "observer-with-recordless-direct",
    ),
)
def test_startup_retires_orphan_sidecar_without_granting_destructive_docker_authority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sidecar_name: str,
    has_recordless_direct_candidate: bool,
) -> None:
    """磁盘尾债不授权 inspect/rm，也不能遮蔽独立的无 owner direct 候选。"""

    state_root = tmp_path / "task-state"
    state_root.mkdir(mode=0o700)
    sidecar = state_root / sidecar_name
    sidecar.write_bytes(("c" * 64 + "\n").encode("ascii"))
    docker_calls: list[tuple[str, ...]] = []
    task_input = _direct_task_input_v1(ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD)
    profile = _direct_profile_v1(task_profile={"mounts": _DIRECT_SERVICE_MOUNTS})
    direct_labels = direct_one_shot_server_labels_v1(task_input, profile=profile)
    candidate_id = "d" * 64

    def record_docker_call(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        docker_calls.append(command)
        if command[1] == "ps":
            stdout = candidate_id + "\n" if has_recordless_direct_candidate else ""
            return subprocess.CompletedProcess(command, 0, stdout, "")
        if command[1] == "inspect" and command[2] == candidate_id:
            document = {
                "Id": candidate_id,
                "Config": {"Image": _IMAGE_REFERENCE, "Labels": dict(direct_labels)},
            }
            return subprocess.CompletedProcess(command, 0, json.dumps([document]), "")
        raise AssertionError(command)

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference=_IMAGE_REFERENCE,
        project_image_manifest_digest=_DIGEST_A,
        task_input_root=(tmp_path / "task-input").resolve(),
        task_state_root=state_root.resolve(),
        command_runner=record_docker_call,
    )
    directory_syncs: list[Path] = []
    monkeypatch.setattr(task_engine_adapter, "_read_boot_id_v1", lambda _path: "boot-id")
    monkeypatch.setattr(_task_files, "_read_root_file_v1", lambda path, *_args, **_deployment: path.read_bytes()
    )
    parent_identity = state_root.stat()
    sync_descriptor = os.fsync

    def track_descriptor_sync(descriptor: int) -> None:
        if os.name == "posix":
            assert os.path.samestat(parent_identity, os.fstat(descriptor))
        directory_syncs.append(state_root)
        sync_descriptor(descriptor)

    monkeypatch.setattr(os, "fsync", track_descriptor_sync)

    if has_recordless_direct_candidate:
        with pytest.raises(LocalLauncherFailure, match="^broker_reconcile_identity_ambiguous$"):
            engine.reconcile_startup()
    else:
        engine.reconcile_startup()

    assert not sidecar.exists()
    assert directory_syncs == [state_root]
    assert sum(command[1] == "ps" for command in docker_calls) == 1
    direct_scan = next(command for command in docker_calls if command[1] == "ps")
    assert {
        item.removeprefix("label=").split("=", 1)[0] for item in direct_scan if item.startswith("label=")
    } == DIRECT_ONE_SHOT_SERVER_LABEL_FIELDS_V1
    assert all(command[1] != "rm" for command in docker_calls)
    assert sum(command[1] == "inspect" for command in docker_calls) == int(has_recordless_direct_candidate)


@pytest.mark.parametrize("with_request", [False, True])
def test_producer_setup_crash_is_recovered_from_owner_without_docker_authority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    with_request: bool,
) -> None:
    """owner 落盘后的 setup 任一点崩溃，重启只按闭集回收且不授予 Docker 写权。"""

    input_root = tmp_path / "task-input"
    result_root = tmp_path / "task-result"
    state_root = tmp_path / "task-state"
    secret_root = tmp_path / "task-secret"
    for root in (input_root, result_root, state_root, secret_root):
        root.mkdir(mode=0o700)
    # 模拟 runtime preparation 在任务 owner 之前按布局 Owner 建立固定根。
    for path in KNOWLEDGE_RUNTIME_DIRECTORY_PATHS_V1:
        (tmp_path / path.name).mkdir(mode=0o700, exist_ok=True)
    task_input = _regular_task_input_v1()
    # 完整制品身份包含源和构建输入，不能等同于 OCI manifest 摘要。
    profile = replace(_profile_v1(), producer_artifact_digest=_DIGEST_B)
    resolved = replace(
        _resolved_profile_v1(),
        allowed_action_codes=frozenset({"collection_delete"}),
        request_mount=({
            "host_source": str(KNOWLEDGE_QDRANT_TASK_ROOT_PATH / "<outbox_ref>" / "request.json"),
            "container_target": str(KNOWLEDGE_REQUEST_TARGET_PATH), "read_only": True,
        } if with_request else None),
    )
    docker_calls: list[tuple[str, ...]] = []

    def record_read_only_docker(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        docker_calls.append(command)
        assert command[1] == "ps"
        return subprocess.CompletedProcess(command, 0, "", "")

    def new_engine() -> PosixDockerOneShotHostTaskEngineV1:
        return PosixDockerOneShotHostTaskEngineV1(
            launcher_invocation_ref=_INVOCATION_REF,
            version_baseline=_VERSION_BASELINE,
            project_image_reference=_IMAGE_REFERENCE,
            project_image_manifest_digest=_DIGEST_A,
            task_input_root=input_root.resolve(),
            task_result_root=result_root.resolve(),
            task_state_root=state_root.resolve(),
            task_secret_root=secret_root.resolve(),
            command_runner=record_read_only_docker,
        )

    first_engine = new_engine()
    monkeypatch.setattr(first_engine._profile_resolver, "resolve", lambda _profile: resolved)
    monkeypatch.setattr(first_engine, "_preflight_resolved_v1", lambda *_args: None)
    # 固定 Linux 挂载解析映射到测试目录；保留任务代码和 request 路径的实际一致性核验。
    original_mount_resolver = task_engine_adapter._resolve_mount_path_v1

    def resolve_test_request(template: str, values: Mapping[str, str]) -> str:
        selected = Path(original_mount_resolver(template, values))
        assert selected == Path(KNOWLEDGE_QDRANT_TASK_ROOT_PATH) / _OUTBOX_REF / "request.json"
        return os.fspath(tmp_path / KNOWLEDGE_QDRANT_TASK_ROOT_PATH.name / _OUTBOX_REF / "request.json")

    if with_request:
        monkeypatch.setattr(task_engine_adapter, "_resolve_mount_path_v1", resolve_test_request)
    monkeypatch.setattr(_task_files, "_mkdir_exact_v1", _portable_mkdir_exact_v1)
    monkeypatch.setattr(_task_files, "_publish_create_new_v1", _portable_write_create_new_v1)
    monkeypatch.setattr(_task_files, "_read_root_file_v1", lambda path, *_args, **_deployment: path.read_bytes()
    )
    monkeypatch.setattr(_task_files, "_fsync_directory_path_v1", lambda _path: None)

    partial_input = input_root / _OUTBOX_REF / "input.json"

    def crash_during_setup(_task_input: OneShotTaskInputV1) -> Never:
        partial_input.parent.mkdir(mode=0o700)
        partial_input.write_bytes(task_input.canonical_bytes)
        raise KeyboardInterrupt

    original_runtime_cleanup = task_engine_adapter._remove_task_runtime_files_v1

    def emulate_process_loss(*_args: object, **_kwargs: object) -> Never:
        raise GeneratorExit

    monkeypatch.setattr(first_engine, "_write_task_input_file_v1", crash_during_setup)
    monkeypatch.setattr(task_engine_adapter, "_remove_task_runtime_files_v1", emulate_process_loss)
    spec = OneShotHostLaunchSpecV1(
        profile=profile,
        task_input=task_input,
        launcher_invocation_ref=_INVOCATION_REF,
        dispatch_ticket="A" * 43,
        server_labels=one_shot_server_labels_v1(
            task_input,
            profile=profile,
            launcher_invocation_ref=_INVOCATION_REF,
        ),
    )

    with pytest.raises(GeneratorExit):
        first_engine.launch(spec)

    owner_path = state_root / f"{_OUTBOX_REF}.json"
    assert owner_path.exists()
    assert partial_input.exists()
    assert not (state_root / f"{_OUTBOX_REF}.create-intent").exists()
    assert not (state_root / f"{_OUTBOX_REF}.container-id").exists()
    assert docker_calls == []

    monkeypatch.setattr(task_engine_adapter, "_remove_task_runtime_files_v1", original_runtime_cleanup)
    monkeypatch.setattr(task_engine_adapter, "_read_boot_id_v1", lambda _path: task_input.host_boot_id)
    second_engine = new_engine()
    second_engine.reconcile_startup()

    assert not owner_path.exists()
    assert not partial_input.parent.exists()
    assert len(docker_calls) == 1
    assert docker_calls[0][1] == "ps"
    assert all(command[1] not in {"inspect", "rm"} for command in docker_calls)


def test_startup_rejects_canonical_producer_owner_with_wrong_filename_before_side_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """状态文件名 A 不能承载 canonical record B；任何 runtime/Docker 动作前必须失败关闭。"""

    docker_calls: list[tuple[str, ...]] = []

    def forbid_docker(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        docker_calls.append(tuple(arguments))
        raise AssertionError("wrong-filename owner must fail before Docker")

    fixture = _regular_recovery_fixture_v1(
        tmp_path,
        command_runner=forbid_docker,
        publish_intent=False,
        publish_sidecar=False,
    )
    record = json.loads(fixture.owner_path.read_bytes())
    record["outbox_ref"] = _ATTEMPT_REF
    fixture.owner_path.write_bytes(canonical_json_bytes_v1(record))
    monkeypatch.setattr(_task_files, "_read_root_file_v1", lambda path, *_args, **_deployment: path.read_bytes()
    )
    monkeypatch.setattr(fixture.engine, "_cleanup_orphan_producer_sidecars_v1", lambda: None)
    monkeypatch.setattr(fixture.engine, "_reconcile_direct_orphans_v1", lambda: None)
    monkeypatch.setattr(fixture.engine, "_reconcile_authoritative_observers_v1", lambda: None)

    with pytest.raises(LocalLauncherFailure, match="^broker_reconcile_identity_ambiguous$"):
        fixture.engine.reconcile_startup()

    assert docker_calls == []
    assert fixture.owner_path.exists()
    assert (fixture.input_root / _OUTBOX_REF / "input.json").exists()
    assert (fixture.result_root / _OUTBOX_REF / "result.json").exists()


def test_startup_preserves_orphan_producer_sidecar_when_create_intent_remains(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """owner 遗失但 create-intent 尚在时，完整 ID sidecar 不是可静默退休的尾债。"""

    fixture = _regular_recovery_fixture_v1(
        tmp_path,
        command_runner=lambda *_args: (_ for _ in ()).throw(AssertionError("no Docker authority")),
        publish_intent=True,
        publish_sidecar=True,
    )
    fixture.owner_path.unlink()
    monkeypatch.setattr(_task_files, "_read_root_file_v1", lambda path, *_args, **_deployment: path.read_bytes()
    )

    with pytest.raises(LocalLauncherFailure, match="^broker_reconcile_identity_ambiguous$"):
        fixture.engine.reconcile_startup()

    assert fixture.intent_path.exists()
    assert fixture.sidecar_path.exists()


def test_recovery_query_preserves_orphan_producer_sidecar_when_create_intent_remains(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RPC 恢复路径与 startup 一致：intent 存在时不能把唯一 full-ID 作为尾债删除。"""

    fixture = _regular_recovery_fixture_v1(
        tmp_path,
        command_runner=lambda *_args: (_ for _ in ()).throw(AssertionError("no Docker authority")),
        publish_intent=True,
        publish_sidecar=True,
    )
    fixture.owner_path.unlink()
    monkeypatch.setattr(_task_files, "_read_root_file_v1", lambda path, *_args, **_deployment: path.read_bytes()
    )

    with pytest.raises(LocalLauncherFailure, match="^broker_reconcile_identity_ambiguous$"):
        fixture.engine.load_verified_task_input(fixture.query)

    assert fixture.intent_path.exists()
    assert fixture.sidecar_path.exists()


def test_producer_create_intent_without_candidate_fails_closed_and_preserves_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """intent 证明 create 可能发生后，空清单不是 absent 证明，必须保留 owner/runtime。"""

    docker_calls: list[tuple[str, ...]] = []

    def empty_candidate_query(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        docker_calls.append(command)
        assert command[1] == "ps"
        return subprocess.CompletedProcess(command, 0, "", "")

    fixture = _regular_recovery_fixture_v1(
        tmp_path,
        command_runner=empty_candidate_query,
        publish_intent=True,
        publish_sidecar=False,
    )
    monkeypatch.setattr(_task_files, "_read_root_file_v1", lambda path, *_args, **_deployment: path.read_bytes()
    )

    with pytest.raises(LocalLauncherFailure, match="^broker_reconcile_identity_ambiguous$"):
        fixture.engine.reconcile_startup()

    assert fixture.owner_path.exists()
    assert fixture.intent_path.exists()
    assert not fixture.sidecar_path.exists()
    assert (fixture.input_root / _OUTBOX_REF / "input.json").read_bytes() == fixture.task_input.canonical_bytes
    assert (fixture.result_root / _OUTBOX_REF / "result.json").read_bytes() == b"{}"
    assert len(docker_calls) == 1
    candidate_query = docker_calls[0]
    assert f"ancestor={fixture.resolved.image_reference}" in candidate_query
    assert {
        item.removeprefix("label=").split("=", 1)[0] for item in candidate_query if item.startswith("label=")
    } == ONE_SHOT_SERVER_LABEL_FIELDS_V1
    assert all(command[1] not in {"inspect", "rm"} for command in docker_calls)


@pytest.mark.skipif(os.name != "posix", reason="未启动任务保留真实 POSIX 恢复输入")
def test_client_exit_does_not_wait_for_unstarted_regular_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """创建后准备失败没有进程可等待；退出保留原身份，不能空等两小时或自动重发。"""
    monkeypatch.setattr(task_engine_adapter, "_require_result_directory_v1", _portable_result_directory_v1)

    def no_docker_mutation(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        assert arguments[1] == "ps"
        return subprocess.CompletedProcess(arguments, 0, "", "")

    fixture = _regular_recovery_fixture_v1(
        tmp_path, command_runner=no_docker_mutation, publish_intent=True, publish_sidecar=True,
    )
    engine = fixture.engine
    (fixture.result_root / _OUTBOX_REF / "result.json").unlink()
    engine._instances[_OUTBOX_REF] = fixture.instance
    monkeypatch.setattr(task_engine_adapter, "_read_boot_id_v1", lambda _path: fixture.task_input.host_boot_id)
    monkeypatch.setattr(engine, "_boottime_ns", lambda: fixture.task_input.preclaim_boottime_ns + 1)
    monkeypatch.setattr(engine, "_inspect_lifecycle_v1", lambda _id: (
        OneShotContainerLifecycleV1.CREATED, None, None, None,
    ))

    def no_wait(_seconds: float) -> Never:
        pytest.fail("未启动容器不应等待任务运行预算")

    monkeypatch.setattr(time, "sleep", no_wait)
    engine.supervise_after_client_exit()
    assert not engine._instances
    assert fixture.owner_path.exists() and fixture.intent_path.exists() and fixture.sidecar_path.exists()
    assert (fixture.input_root / _OUTBOX_REF / "input.json").exists()


@pytest.mark.skipif(os.name != "posix", reason="采用后清理使用真实 POSIX 原子落盘")
@pytest.mark.parametrize("cleanup_interruption", [None, "after_runtime", "after_owner"])
def test_client_exit_preserves_regular_evidence_for_new_launcher_reconciliation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cleanup_interruption: str | None,
) -> None:
    """client 退出只释放内存；新 launcher 仍可加载输入、观察结果并最终清理。"""

    monkeypatch.setattr(task_engine_adapter, "_require_result_directory_v1", _portable_result_directory_v1)
    if os.geteuid() != 0:
        monkeypatch.setattr(_task_files, "_publish_create_new_v1", _portable_write_create_new_v1)
    docker_calls: list[tuple[str, ...]] = []

    def empty_direct_scan(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        docker_calls.append(command)
        assert command[1] == "ps"
        return subprocess.CompletedProcess(command, 0, "", "")

    fixture = _regular_recovery_fixture_v1(
        tmp_path,
        command_runner=empty_direct_scan,
        publish_intent=True,
        publish_sidecar=True,
    )
    first_engine = fixture.engine
    first_engine._instances[_OUTBOX_REF] = fixture.instance  # noqa: SLF001
    monkeypatch.setattr(
        first_engine,
        "_inspect_lifecycle_v1",
        lambda _container_id: (
            OneShotContainerLifecycleV1.EXITED,
            None,
            datetime(2026, 9, 2, tzinfo=UTC),
            0,
        ),
    )

    first_engine.supervise_after_client_exit()

    assert first_engine._instances == {}  # noqa: SLF001
    assert fixture.owner_path.exists()
    assert fixture.intent_path.exists()
    assert fixture.sidecar_path.exists()
    assert (fixture.input_root / _OUTBOX_REF / "input.json").exists()
    assert (fixture.result_root / _OUTBOX_REF / "result.json").exists()

    second_engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference=_IMAGE_REFERENCE,
        project_image_manifest_digest=_DIGEST_A,
        task_input_root=fixture.input_root.resolve(),
        task_result_root=fixture.result_root.resolve(),
        task_state_root=fixture.state_root.resolve(),
        task_secret_root=fixture.secret_root.resolve(),
        command_runner=empty_direct_scan,
        boottime_ns=lambda: 200,
        clock=lambda: datetime(2026, 9, 2, tzinfo=UTC),
    )
    monkeypatch.setattr(second_engine._profile_resolver, "resolve", lambda _profile: fixture.resolved)
    monkeypatch.setattr(second_engine, "_verify_recovered_labels_v1", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        second_engine,
        "_require_bound_direct_recovery_container_id_v1",
        lambda *_args, **_deployment: None,
    )
    monkeypatch.setattr(_task_files, "_read_root_file_v1", lambda path, *_args, **_deployment: path.read_bytes()
    )
    monkeypatch.setattr(
        task_engine_adapter,
        "_read_boot_id_v1",
        lambda _path: fixture.task_input.host_boot_id,
    )
    monkeypatch.setattr(_task_files, "_fsync_directory_path_v1", lambda _path: None)

    second_engine.reconcile_startup()
    recovered_input = second_engine.load_verified_task_input(fixture.query)
    monkeypatch.setattr(
        second_engine,
        "_inspect_lifecycle_v1",
        lambda _container_id: (
            OneShotContainerLifecycleV1.EXITED,
            None,
            datetime(2026, 9, 2, tzinfo=UTC),
            0,
        ),
    )
    observation = second_engine.observe(fixture.query)
    monkeypatch.setattr(second_engine, "_remove_container_and_require_absent_v1", lambda _id: True)
    receipt_path = fixture.state_root / f"{_OUTBOX_REF}.cleanup.json"
    with pytest.raises(LocalLauncherFailure, match="broker_cleanup_failed"):
        second_engine.cleanup(fixture.query, result_adopted=False)
    assert not receipt_path.exists() and (fixture.input_root / _OUTBOX_REF).exists()
    if cleanup_interruption is not None:
        if cleanup_interruption == "after_runtime":
            original_cleanup = task_engine_adapter._remove_task_runtime_files_v1
            def interrupt_runtime[**P](action: Callable[P, None]) -> Callable[P, None]:
                def run(*args: P.args, **kwargs: P.kwargs) -> None:
                    action(*args, **kwargs)
                    raise OSError("interrupted adopted cleanup")
                return run
            with monkeypatch.context() as phase:
                phase.setattr(task_engine_adapter, "_remove_task_runtime_files_v1", interrupt_runtime(original_cleanup))
                with pytest.raises(OSError, match="interrupted adopted cleanup"):
                    second_engine.cleanup(fixture.query, result_adopted=True)
        else:
            original_retire = second_engine._cleanup_producer_recovery_owner_v1
            def interrupt_owner(outbox_ref: str) -> None:
                original_retire(outbox_ref)
                raise OSError("interrupted owner retirement")
            with monkeypatch.context() as phase:
                phase.setattr(second_engine, "_cleanup_producer_recovery_owner_v1", interrupt_owner)
                with pytest.raises(OSError, match="interrupted owner retirement"):
                    second_engine.cleanup(fixture.query, result_adopted=True)
        assert receipt_path.exists() and not (fixture.input_root / _OUTBOX_REF).exists()
        second_engine._instances.clear()
        residual = second_engine.inspect_task_residual(
            fixture.query.profile, launcher_invocation_ref=_INVOCATION_REF,
            dispatch_ticket=fixture.query.dispatch_ticket,
        )
        assert residual is not None and residual.task_input.canonical_bytes == fixture.task_input.canonical_bytes
    second_engine.cleanup(fixture.query, result_adopted=True)
    assert not receipt_path.exists()

    assert recovered_input == fixture.task_input
    assert observation.observation.container_lifecycle_state is OneShotContainerLifecycleV1.EXITED
    assert observation.observation.producer_result_state is OneShotProducerResultStateV1.PRESENT
    assert second_engine._instances == {}  # noqa: SLF001
    assert not (fixture.input_root / _OUTBOX_REF).exists()
    assert not (fixture.result_root / _OUTBOX_REF).exists()
    assert not fixture.owner_path.exists()
    assert not fixture.intent_path.exists()
    assert not fixture.sidecar_path.exists()


@pytest.mark.parametrize("missing_fixed_root", [None, "task-input", "task-result", "task-secret", "qdrant-task"])
def test_producer_cleanup_response_loss_is_idempotent_after_exact_empty_proof(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing_fixed_root: str | None,
) -> None:
    """公开 cleanup 仅凭完整 ID、完整 labels 和全部固定路径空态接受响应丢失重试。"""

    input_root = tmp_path / "task-input"
    result_root = tmp_path / "task-result"
    state_root = tmp_path / "task-state"
    secret_root = tmp_path / "task-secret"
    state_root.mkdir(mode=0o700)
    request_path = tmp_path / KNOWLEDGE_QDRANT_TASK_ROOT_PATH.name / _OUTBOX_REF / "request.json"
    for root in (input_root, result_root, secret_root, request_path.parent.parent):
        root.mkdir(mode=0o700)
    if missing_fixed_root is not None:
        (tmp_path / missing_fixed_root).rmdir()
    docker_calls: list[tuple[str, ...]] = []

    def empty_docker_query(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        docker_calls.append(command)
        assert command[1] == "ps"
        return subprocess.CompletedProcess(command, 0, "", "")

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference=_IMAGE_REFERENCE,
        project_image_manifest_digest=_DIGEST_A,
        task_input_root=input_root.resolve(),
        task_result_root=result_root.resolve(),
        task_state_root=state_root.resolve(),
        task_secret_root=secret_root.resolve(),
        command_runner=empty_docker_query,
    )
    resolved = replace(
        _resolved_profile_v1(),
        request_mount={"host_source": "request-template"},
    )
    monkeypatch.setattr(engine._profile_resolver, "resolve", lambda _profile: resolved)
    monkeypatch.setattr(
        task_engine_adapter,
        "_resolve_mount_path_v1",
        lambda _template, _values: os.fspath(request_path),
    )
    checked_paths: list[Path] = []
    expected_absent_paths = {
        state_root / f"{_OUTBOX_REF}.json",
        state_root / f"{_OUTBOX_REF}.container-id",
        state_root / f"{_OUTBOX_REF}.create-intent",
        input_root / _OUTBOX_REF,
        result_root / _OUTBOX_REF,
        secret_root / _OUTBOX_REF,
        request_path.parent,
    }
    original_lstat = os.lstat

    def observe_absence(path: str | os.PathLike[str]) -> os.stat_result:
        selected = Path(path)
        if selected in expected_absent_paths:
            checked_paths.append(selected)
        return original_lstat(path)

    monkeypatch.setattr(os, "lstat", observe_absence)
    if os.name == "posix":
        original_stat = os.stat
        parent_identities: dict[tuple[int, int], Path] = {}
        for parent in {path.parent for path in expected_absent_paths}:
            if parent.exists():
                details = original_stat(parent)
                parent_identities[details.st_dev, details.st_ino] = parent

        def observe_bound_absence(
            path: str | os.PathLike[str], *, dir_fd: int | None = None, follow_symlinks: bool = True,
        ) -> os.stat_result:
            if dir_fd is not None:
                parent = os.fstat(dir_fd)
                selected_parent = parent_identities.get((parent.st_dev, parent.st_ino))
                if selected_parent is not None:
                    selected = selected_parent / path
                    if selected in expected_absent_paths:
                        assert not follow_symlinks
                        checked_paths.append(selected)
            return original_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

        monkeypatch.setattr(os, "stat", observe_bound_absence)
    query = OneShotHostObservationQueryV1(
        profile=_profile_v1(),
        launcher_invocation_ref=_INVOCATION_REF,
        dispatch_ticket="A" * 43,
        dispatch_mode=OneShotDispatchModeV1.RECONCILE_ONLY,
        outbox_ref=_OUTBOX_REF,
        attempt_count=1,
        bound_container_id="c" * 64,
    )

    if missing_fixed_root is not None:
        with pytest.raises(LocalLauncherFailure, match="broker_cleanup_identity_missing"):
            engine.cleanup(query, result_adopted=True)
        assert docker_calls == []
        return
    engine.cleanup(query, result_adopted=True)
    engine.cleanup(query, result_adopted=True)

    assert set(checked_paths) == expected_absent_paths
    assert all(checked_paths.count(path) == 2 for path in expected_absent_paths)
    exact_id_queries = [command for command in docker_calls if "id=" + "c" * 64 in command]
    label_queries = [command for command in docker_calls if f"label=outbox_ref={_OUTBOX_REF}" in command]
    assert len(exact_id_queries) == 2
    assert len(label_queries) == 2
    assert all("label=attempt_count=1" in command for command in label_queries)
    assert engine._instances == {}  # noqa: SLF001
    assert list(state_root.iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="采用后清理使用真实 POSIX 原子落盘")
def test_writer_revoke_observation_response_loss_preserves_probe_until_adopted_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """撤销成功后的观察回复即使丢失，probe 也只能在采纳后的 cleanup 删除。"""

    monkeypatch.setattr(task_engine_adapter, "_require_result_directory_v1", _portable_result_directory_v1)
    if os.geteuid() != 0:
        monkeypatch.setattr(_task_files, "_publish_create_new_v1", _portable_write_create_new_v1)
    fixture = _regular_recovery_fixture_v1(
        tmp_path,
        command_runner=lambda arguments, *_args: subprocess.CompletedProcess(arguments, 0, "", ""),
        action_code="writer_credential_revoke",
        writer_operation_ref=_PACKAGE_REF,
        publish_intent=True,
        publish_sidecar=True,
    )
    fixture.engine._instances[_OUTBOX_REF] = fixture.instance  # noqa: SLF001
    probe_directory = fixture.secret_root / _PACKAGE_REF
    probe_directory.mkdir(mode=0o700)
    probe_path = probe_directory / "qdrant_writer_jwt"
    probe_path.write_bytes(b"writer-probe")
    removed_probe_directories: list[Path] = []

    monkeypatch.setattr(
        fixture.engine,
        "_inspect_lifecycle_v1",
        lambda _container_id: (
            OneShotContainerLifecycleV1.EXITED,
            None,
            datetime(2026, 9, 2, tzinfo=UTC),
            0,
        ),
    )
    monkeypatch.setattr(
        task_engine_adapter, "_read_stored_task_input_v1", lambda _path, **_deployment: fixture.task_input
    )
    # writer_credential_revoke 的 finalize 分支只能保留 probe，不能提前转交或删除。
    fixture.engine.observe(fixture.query)
    assert probe_path.exists()

    def remove_probe(directory: Path, **_deployment: object) -> None:
        removed_probe_directories.append(directory)
        (directory / "qdrant_writer_jwt").unlink()
        directory.rmdir()

    monkeypatch.setattr(fixture.engine, "_require_producer_recovery_owner_v1", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(fixture.engine, "_remove_container_and_require_absent_v1", lambda _container_id: True)
    monkeypatch.setattr(fixture.engine._profile_resolver, "resolve", lambda _profile: fixture.resolved)
    monkeypatch.setattr(task_engine_adapter, "_remove_revoked_writer_secret_v1", remove_probe)
    monkeypatch.setattr(_task_files, "_read_root_file_v1", lambda path, *_args, **_deployment: path.read_bytes()
    )
    monkeypatch.setattr(_task_files, "_fsync_directory_path_v1", lambda _path: None)

    fixture.engine.cleanup(fixture.query, result_adopted=True)

    assert removed_probe_directories == [probe_directory]
    assert not probe_path.exists()
    assert not probe_directory.exists()


@pytest.mark.parametrize(
    ("directory_owner", "accepted"),
    (
        ((0, 0), True),
        ((10032, 10100), True),
        ((0, 10100), False),
        ((10032, 0), False),
    ),
    ids=("root", "producer", "root-producer-gid-cross", "producer-root-gid-cross"),
)
def test_finalize_qdrant_secret_transition_accepts_only_exact_directory_owner_pairs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    directory_owner: tuple[int, int],
    accepted: bool,
) -> None:
    """finalize 只接受 root 或 producer 的完整 UID/GID 对，交叉对不得进入 handoff。"""

    fixture = _regular_recovery_fixture_v1(
        tmp_path,
        command_runner=lambda arguments, *_args: subprocess.CompletedProcess(arguments, 0, "", ""),
        action_code="writer_credential_issue",
        publish_intent=False,
        publish_sidecar=False,
    )
    produced_directory = tmp_path / "produced"
    produced_directory.mkdir(mode=0o700)
    (produced_directory / "qdrant_writer_jwt").write_bytes(b"sealed-secret")
    instance = replace(
        fixture.instance,
        action_code="writer_credential_issue",
        produced_secret_directory=produced_directory,
        produced_secret_ids=("qdrant_writer_jwt",),
    )
    current_owner = [directory_owner]
    real_lstat = os.lstat
    handoffs: list[Path] = []

    def controlled_lstat(path: str | os.PathLike[str]) -> os.stat_result:
        if Path(path) == produced_directory:
            # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
            return cast(
                os.stat_result,
                SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=current_owner[0][0], st_gid=current_owner[0][1]),
            )
        return real_lstat(path)

    def chown_directory(path: str | os.PathLike[str], uid: int, gid: int) -> None:
        assert Path(path) == produced_directory
        current_owner[0] = (uid, gid)

    monkeypatch.setattr(os, "lstat", controlled_lstat)
    monkeypatch.setattr(os, "chown", chown_directory, raising=False)
    monkeypatch.setattr(
        task_engine_adapter, "_read_stored_task_input_v1", lambda _path, **_deployment: fixture.task_input
    )
    monkeypatch.setattr(_task_files, "_read_root_file_v1", lambda *_args, **_deployment: b"management-key")
    monkeypatch.setattr(task_engine_adapter, "_require_ascii_secret_line_v1", lambda _raw: None)
    monkeypatch.setattr(task_engine_adapter, "_handoff_qdrant_secret_v1", lambda path, **_kwargs: handoffs.append(path))
    monkeypatch.setattr(fixture.engine._profile_resolver, "resolve", lambda _profile: fixture.resolved)

    if accepted:
        fixture.engine._finalize_qdrant_secret_transition_v1(instance)  # noqa: SLF001
        assert handoffs == [produced_directory / "qdrant_writer_jwt"]
        assert current_owner == [(0, 0)]
    else:
        with pytest.raises(OSError, match="directory identity"):
            fixture.engine._finalize_qdrant_secret_transition_v1(instance)  # noqa: SLF001
        assert handoffs == []


@pytest.mark.parametrize(
    ("initial_owner", "accepted"),
    (
        ((10033, 10100), True),
        ((10020, 10020), True),
        ((10033, 10020), False),
        ((10020, 10100), False),
    ),
    ids=("producer", "consumer", "producer-consumer-gid-cross", "consumer-producer-gid-cross"),
)
def test_qdrant_secret_handoff_accepts_only_exact_file_owner_pairs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    initial_owner: tuple[int, int],
    accepted: bool,
) -> None:
    """handoff 本身也以完整 pair 判断；交叉 UID/GID 不得进入 token 校验或 chown。"""

    secret_path = tmp_path / "qdrant_writer_jwt"
    secret_path.write_bytes(b"sealed-secret")
    state = [initial_owner]
    validations: list[str] = []
    chowns: list[tuple[int, int]] = []

    def owned_stat() -> os.stat_result:
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        return cast(
            os.stat_result,
            SimpleNamespace(
                st_mode=stat.S_IFREG | 0o400,
                st_nlink=1,
                st_uid=state[0][0],
                st_gid=state[0][1],
                st_size=len(b"sealed-secret"),
                st_dev=7,
                st_ino=11,
                st_mtime_ns=13,
                st_ctime_ns=17,
            ),
        )

    monkeypatch.setattr(os, "fstat", lambda _descriptor: owned_stat())
    monkeypatch.setattr(os, "lstat", lambda _path: owned_stat())
    monkeypatch.setattr(os, "pread", lambda _descriptor, _size, _offset: b"sealed-secret", raising=False)
    monkeypatch.setattr(os, "fchmod", lambda *_args: None, raising=False)
    monkeypatch.setattr(os, "fsync", lambda _descriptor: None)

    def fchown(_descriptor: int, uid: int, gid: int) -> None:
        chowns.append((uid, gid))
        state[0] = (uid, gid)

    monkeypatch.setattr(os, "fchown", fchown, raising=False)
    monkeypatch.setattr(task_engine_adapter, "_require_ascii_secret_line_v1", lambda _raw: validations.append("ascii"))
    monkeypatch.setattr(
        task_engine_adapter,
        "_require_qdrant_hs256_signature_v1",
        lambda *_args, **_kwargs: validations.append("signature"),
    )
    monkeypatch.setattr(
        task_engine_adapter,
        "_validate_writer_token_binding_v1",
        lambda *_args, **_kwargs: validations.append("binding"),
    )

    if accepted:
        task_engine_adapter._handoff_qdrant_secret_v1(  # noqa: SLF001
            secret_path,
            producer_uid=10033,
            producer_gid=10100,
            consumer_uid=10020,
            consumer_gid=10020,
            management_key=bytearray(b"management-key"),
            action_code="writer_credential_issue",
            payload={},
        )
        assert validations == ["ascii", "signature", "binding"]
        assert state == [(10020, 10020)]
        assert chowns == ([(10020, 10020)] if initial_owner == (10033, 10100) else [])
    else:
        with pytest.raises(OSError, match="produced secret identity"):
            task_engine_adapter._handoff_qdrant_secret_v1(  # noqa: SLF001
                secret_path,
                producer_uid=10033,
                producer_gid=10100,
                consumer_uid=10020,
                consumer_gid=10020,
                management_key=bytearray(b"management-key"),
                action_code="writer_credential_issue",
                payload={},
            )
        assert validations == []
        assert chowns == []


@pytest.mark.parametrize(("kind", "conflict"), (
    (ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING, None),
    (ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING, "nested"),
    (ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING, "unavailable"),
    (ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD, "workspace"),
))
def test_direct_launch_reads_only_its_operation_and_write_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: ImportBuildOperationKindV1, conflict: str | None,
) -> None:
    """通过正常 launch 检查无关资源不会被读取，相关父子容器和同一尝试的写入目标仍受保护。"""
    harness = _portable_direct_launch_harness_v1(tmp_path, monkeypatch, operation_kind=kind)
    run = harness.engine._run  # noqa: SLF001
    binding = harness.spec.task_input.authority_binding
    selectors = [
        f"label=operation_ref={binding.operation_ref}",
        f"label=com.lyraflock-kb.operation-ref={binding.operation_ref}",
    ]
    if isinstance(binding, KnowledgeBuildIdentityContextBindingV1):
        selectors.append(f"volume={KNOWLEDGE_BUILD_STAGING_ROOT_PATH}/{binding.attempt_ref}")
    seen: list[str] = []

    def observe(args: Sequence[str], timeout: int, check: bool) -> subprocess.CompletedProcess[str]:
        if args[1] != "ps":
            return run(args, timeout, check)
        selector = args[args.index("--filter") + 1]
        assert args[1:] == ("ps", "--all", "--no-trunc", "--filter", selector, "--format", "{{.ID}}")
        assert selector == selectors[len(seen)]
        seen.append(selector)
        if conflict == "unavailable" and selector == selectors[-1]:
            return subprocess.CompletedProcess(args, 1, "", "unavailable")
        occupied = conflict is not None and selector == selectors[-1]
        return subprocess.CompletedProcess(args, 0, "a" * 64 if occupied else "", "")

    monkeypatch.setattr(harness.engine, "_run", observe)
    if conflict is None:
        assert harness.engine.launch_direct(harness.spec) == "c" * 64
    else:
        with pytest.raises(LocalLauncherFailure, match="^broker_reconcile_identity_ambiguous$"):
            harness.engine.launch_direct(harness.spec)
        assert harness.events == []
    assert seen == selectors


def test_build_does_not_adopt_an_existing_attempt_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """同空间 CAS 可复用，未知尝试的已有输出不得接管或删除。"""
    task = _direct_task_input_v1(ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD)
    binding = cast(KnowledgeBuildIdentityContextBindingV1, task.authority_binding)
    stage = tmp_path / binding.attempt_ref
    stage.mkdir()
    marker = stage / "existing-output"
    marker.write_bytes(b"previous attempt")
    visited: list[Path] = []
    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF, version_baseline=_VERSION_BASELINE,
        project_image_reference=_IMAGE_REFERENCE, project_image_manifest_digest=_DIGEST_A,
    )
    def existing_directory(path: Path, *_args: object, **_kwargs: object) -> Never:
        visited.append(path)
        raise LocalLauncherFailure("broker_runtime_path_exists")

    monkeypatch.setattr(engine, "_deployment_paths", SimpleNamespace(host_path=lambda logical: tmp_path / logical.name))
    monkeypatch.setattr(_task_files, "_verify_root_anchored_mount_source_v1", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_task_files, "_require_root_directory_v1", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_task_files, "_mkdir_exact_v1", existing_directory)
    monkeypatch.setattr(task_engine_adapter, "_require_directory_v1", lambda *_args, **_kwargs: None)
    with pytest.raises(LocalLauncherFailure, match="^broker_runtime_path_exists$"):
        engine._prepare_direct_storage_v1(task, _resolved_direct_profile_v1())  # noqa: SLF001
    assert visited == [tmp_path / canonical_space_cas_leaf_v1(binding.space_ref), stage]
    assert marker.read_bytes() == b"previous attempt"


@pytest.mark.parametrize("lookup", ("absent", "present", "unavailable"))
def test_direct_reconcile_rechecks_a_listed_container_after_inspect_fails(tmp_path: Path, lookup: str) -> None:
    """并行任务可以在枚举和回读之间清理容器。只有按完整 ID 确认消失才继续启动。"""
    container_id = "c" * 64
    observations: list[str] = []

    def run(arguments: Sequence[str], _timeout_seconds: int, _check: bool) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        if command[1] == "ps" and any(arg.startswith("label=") for arg in command):
            observations.append("list")
            return subprocess.CompletedProcess(command, 0, container_id + "\n", "")
        if command[1:] == ("inspect", container_id):
            observations.append("inspect")
            return subprocess.CompletedProcess(command, 1, "[]", "container unavailable")
        if command[1] == "ps" and f"id={container_id}" in command and "--no-trunc" in command:
            observations.append("exact-id")
            return subprocess.CompletedProcess(
                command, int(lookup == "unavailable"), container_id + "\n" if lookup == "present" else "", "",
            )
        raise AssertionError(command)

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF, version_baseline=_VERSION_BASELINE,
        project_image_reference=_IMAGE_REFERENCE, project_image_manifest_digest=_DIGEST_A,
        task_state_root=tmp_path.resolve(), command_runner=run,
    )
    if lookup == "absent":
        engine._reconcile_direct_orphans_v1()  # noqa: SLF001
    else:
        with pytest.raises(LocalLauncherFailure, match="^broker_reconcile_identity_ambiguous$"):
            engine._reconcile_direct_orphans_v1()  # noqa: SLF001
    assert observations == ["list", "inspect", "exact-id"]


@pytest.mark.parametrize("same_boot", (True, False), ids=("same-boot", "previous-boot"))
def test_direct_reconcile_refuses_recordless_container_for_every_boot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    same_boot: bool,
) -> None:
    """无账本候选不因 boot 相同或不同而获得删除授权。"""

    state_root = tmp_path / "task-state"
    state_root.mkdir()
    task_input = _direct_task_input_v1(ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD)
    profile = _direct_profile_v1(task_profile={"mounts": _DIRECT_SERVICE_MOUNTS})
    labels = direct_one_shot_server_labels_v1(task_input, profile=profile)
    commands: list[tuple[str, ...]] = []

    def run(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        commands.append(command)
        if command[1] == "ps":
            return subprocess.CompletedProcess(command, 0, "c" * 64 + "\n", "")
        if command[1] == "inspect":
            document = {
                "Id": "c" * 64,
                "Config": {"Image": _IMAGE_REFERENCE, "Labels": dict(labels)},
            }
            return subprocess.CompletedProcess(command, 0, json.dumps([document]), "")
        raise AssertionError(command)

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference=_IMAGE_REFERENCE,
        project_image_manifest_digest=_DIGEST_A,
        task_state_root=state_root.resolve(),
        command_runner=run,
    )
    current_boot_id = task_input.host_boot_id if same_boot else "12345678-1234-4234-8234-123456789abd"
    monkeypatch.setattr(task_engine_adapter, "_read_boot_id_v1", lambda _path: current_boot_id)

    with pytest.raises(LocalLauncherFailure, match="broker_reconcile_identity_ambiguous"):
        engine._reconcile_direct_orphans_v1()  # noqa: SLF001

    assert all(command[1:3] != ("rm", "--force") for command in commands)


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() != 0,
    reason="requires real Linux flock and root-owned recovery files",
)
@pytest.mark.requires_root
def test_direct_reconcile_rejects_busy_record_with_mismatched_owner_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """busy 记录的 starttime 不符时不得枚举 Docker 或触碰任何运行文件。"""

    task_input = _direct_task_input_v1(ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD)
    profile = _direct_profile_v1(task_profile={"mounts": _DIRECT_SERVICE_MOUNTS})
    record = _records.DirectRecoveryRecordV1(  # noqa: SLF001
        operation_ref=_OPERATION_REF,
        launcher_invocation_ref=_INVOCATION_REF,
        host_boot_id=task_input.host_boot_id,
        owner_pid=os.getpid(),
        owner_starttime_ticks=777,
        image_reference=_IMAGE_REFERENCE,
        operation_kind=task_input.operation_kind,
        server_labels=direct_one_shot_server_labels_v1(task_input, profile=profile),
        runtime_file_names=("import-build-task.json",),
    )
    state_root = tmp_path / "task-state"
    state_root.mkdir(mode=0o700)
    input_root = tmp_path / "task-input"
    input_root.mkdir(mode=0o700)
    runtime_directory = input_root / _OPERATION_REF
    runtime_directory.mkdir(mode=0o700)
    runtime_file = runtime_directory / "import-build-task.json"
    runtime_file.write_bytes(b"preserve")
    record_path = state_root / f"direct-{_OPERATION_REF}.json"
    owner = _task_files._publish_locked_direct_recovery_record_v1(  # noqa: SLF001
        record_path,
        record.canonical_bytes,
    )
    docker_calls: list[tuple[str, ...]] = []

    def forbidden_docker(arguments: Sequence[str], *_args: object) -> subprocess.CompletedProcess[str]:
        docker_calls.append(tuple(arguments))
        raise AssertionError(arguments)

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference=_IMAGE_REFERENCE,
        project_image_manifest_digest=_DIGEST_A,
        task_input_root=input_root.resolve(),
        task_state_root=state_root.resolve(),
        proc_root=(tmp_path / "proc").resolve(),
        command_runner=forbidden_docker,
    )
    monkeypatch.setattr(task_engine_adapter, "_read_process_starttime_ticks_v1", lambda *_args: 778)
    monkeypatch.setattr(task_engine_adapter, "_read_boot_id_v1", lambda _path: task_input.host_boot_id)

    try:
        with pytest.raises(LocalLauncherFailure, match="broker_reconcile_identity_ambiguous"):
            engine._reconcile_direct_orphans_v1()  # noqa: SLF001
        assert docker_calls == []
        assert record_path.exists()
        assert runtime_file.read_bytes() == b"preserve"
    finally:
        owner.close()
        record_path.unlink(missing_ok=True)


@pytest.mark.parametrize("invalid_identity", ("image", "artifact"))
def test_direct_recovery_record_rejects_malformed_identity(invalid_identity: str) -> None:
    """镜像与制品摘要虽不相等，仍分别拒绝非规范摘要。"""

    task_input = _direct_task_input_v1(ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD)
    profile = _direct_profile_v1(task_profile={"mounts": _DIRECT_SERVICE_MOUNTS})
    labels = dict(direct_one_shot_server_labels_v1(task_input, profile=profile))
    labels["producer_artifact_digest"] = "invalid" if invalid_identity == "artifact" else _DIGEST_B

    with pytest.raises(ValueError, match="direct recovery record"):
        _records.DirectRecoveryRecordV1(  # noqa: SLF001
            operation_ref=_OPERATION_REF,
            launcher_invocation_ref=_INVOCATION_REF,
            host_boot_id=task_input.host_boot_id,
            owner_pid=4321,
            owner_starttime_ticks=777,
            image_reference="example.invalid/worker@invalid" if invalid_identity == "image" else _IMAGE_REFERENCE,
            operation_kind=task_input.operation_kind,
            server_labels=labels,
            runtime_file_names=("import-build-task.json",),
        )


@pytest.mark.parametrize("fault", ("baseline_write", "secret_verify"))
def test_direct_staging_fault_removes_every_created_runtime_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    """基线写入或 Secret 验证中途失败时，cleanup ledger 不遗留文件。"""

    input_root = tmp_path / "task-input"
    input_root.mkdir()
    state_root = tmp_path / "task-state"
    state_root.mkdir()
    task_input = _direct_task_input_v1(ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING)
    profile = _direct_profile_v1(task_profile={"mounts": _DIRECT_SERVICE_MOUNTS})
    spec = OneShotDirectHostLaunchSpecV1(
        profile=profile,
        task_input=task_input,
        dispatch_ticket="A" * 43,
        server_labels=direct_one_shot_server_labels_v1(task_input, profile=profile),
    )
    postgres_profile = _profiles.ResolvedSecretFileV1(  # noqa: SLF001
        secret_id="postgres_import_build_service_credentials",
        storage_class="host_static",
        host_path="/etc/lyraflock-kb/secrets/postgres_import_build_service_credentials",
        container_path="/run/secrets/postgres_import_build_service_credentials",
        format_code="libpq_uri_utf8_single_line",
        scope_field=None,
    )
    resolved = _resolved_direct_profile_v1(
        consumed_secret_profiles=(postgres_profile,) if fault == "secret_verify" else (),
    )
    docker_calls: list[tuple[str, ...]] = []

    def run_docker(arguments: Sequence[str], *_args: object) -> subprocess.CompletedProcess[str]:
        docker_calls.append(tuple(arguments))
        return subprocess.CompletedProcess(arguments, 0, stdout="", stderr="")

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference=_IMAGE_REFERENCE,
        project_image_manifest_digest=_DIGEST_A,
        document_processing_artifacts=_document_processing_artifacts_v1(),
        task_input_root=input_root.resolve(),
        task_state_root=state_root.resolve(),
        command_runner=run_docker,
        import_package_ref_resolver=lambda *_args: _PACKAGE_REF,
        boottime_ns=lambda: 200,
        content_task_broker_process_factory=_BrokerProcessFactoryProbe(),
    )

    def write(path: Path, payload: bytes, mode: int, **_deployment: object) -> None:
        if fault == "baseline_write" and path.name == "version-baseline.json":
            raise OSError("injected baseline write failure")
        _portable_write_create_new_v1(path, payload, mode)

    def require_secret(path: Path, **_kwargs: object) -> None:
        if fault == "secret_verify" and path.name.startswith("secret-"):
            raise OSError("injected secret verify failure")

    monkeypatch.setattr(engine._profile_resolver, "resolve", lambda _profile: resolved)
    monkeypatch.setattr(engine, "_preflight_resolved_v1", lambda *_args: None)
    monkeypatch.setattr(engine, "_require_direct_launch_scope_clear_v1", lambda *_args: None)
    monkeypatch.setattr(engine, "_direct_service_mounts_v1", lambda *_args: ())
    monkeypatch.setattr(engine, "_prepare_direct_storage_v1", lambda *_args: None)
    monkeypatch.setattr(engine, "_current_process_identity_v1", lambda: (1234, 5678))
    monkeypatch.setattr(task_engine_adapter, "_read_boot_id_v1", lambda _path: task_input.host_boot_id)
    monkeypatch.setattr(_task_files, "_mkdir_exact_v1", _portable_mkdir_exact_v1)
    monkeypatch.setattr(_task_files, "_write_create_new_v1", write)
    monkeypatch.setattr(
        task_engine_adapter,
        "reconcile_content_task_broker_operation_root_v1",
        lambda *_args, **_deployment: None,
    )
    monkeypatch.setattr(_task_files, "_read_owned_file_v1",
        lambda path, **_kwargs: (
            path.read_bytes() if path.name == "document-processing-runtime-binding.json" else b"secret"
        ),
    )
    monkeypatch.setattr(os, "O_CLOEXEC", 0, raising=False)
    monkeypatch.setattr(os, "fchmod", lambda *_args: None, raising=False)
    monkeypatch.setattr(os, "chown", lambda *_args: None, raising=False)
    monkeypatch.setattr(task_engine_adapter, "_require_secret_file_v1", require_secret)

    with pytest.raises(LocalLauncherFailure, match="task_mount_capability_unavailable"):
        engine.launch_direct(spec)

    assert not (input_root / _OPERATION_REF).exists()
    assert engine._direct_instances == {}  # noqa: SLF001
    assert docker_calls == []


def test_direct_cleanup_attempts_full_ledger_after_one_unlink_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """单个叶文件删除失败不得跳过其余 ledger 或空目录清理尝试。"""

    runtime_directory = tmp_path / "operation"
    runtime_directory.mkdir()
    removable = runtime_directory / "removable"
    blocked = runtime_directory / "blocked"
    removable.write_bytes(b"remove")
    blocked.write_bytes(b"preserve")
    original_unlink = Path.unlink
    unlink_attempts: list[Path] = []
    rmdir_attempts: list[Path] = []

    def unlink(path: Path, *, missing_ok: bool = False) -> None:
        unlink_attempts.append(path)
        if path == blocked:
            raise OSError("injected unlink failure")
        original_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    parent_identity = runtime_directory.parent.stat()
    rmdir_at = os.rmdir

    def track_rmdir_at(leaf: str, *, dir_fd: int) -> None:
        if os.name == "posix":
            assert os.path.samestat(parent_identity, os.fstat(dir_fd))
        if leaf == runtime_directory.name:
            rmdir_attempts.append(runtime_directory)
        rmdir_at(leaf, dir_fd=dir_fd)

    monkeypatch.setattr(os, "rmdir", track_rmdir_at)

    with pytest.raises(LocalLauncherFailure, match="broker_runtime_cleanup_failed"):
        PosixDockerOneShotHostTaskEngineV1._cleanup_direct_runtime_v1(  # noqa: SLF001
            runtime_directory,
            (removable, blocked),
            remove_directory=True,
        )

    assert unlink_attempts == [blocked, removable]
    assert not removable.exists()
    assert blocked.exists()
    assert rmdir_attempts == [runtime_directory]


def test_direct_staging_preserves_preexisting_operation_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """已存在的 operation 目录不属于本 invocation，启动失败也不得删除。"""

    input_root = tmp_path / "task-input"
    operation_directory = input_root / _OPERATION_REF
    operation_directory.mkdir(parents=True)
    state_root = tmp_path / "task-state"
    state_root.mkdir()
    task_input = _direct_task_input_v1(ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING)
    profile = _direct_profile_v1(task_profile={"mounts": _DIRECT_SERVICE_MOUNTS})
    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference=_IMAGE_REFERENCE,
        project_image_manifest_digest=_DIGEST_A,
        document_processing_artifacts=_document_processing_artifacts_v1(),
        task_input_root=input_root.resolve(),
        task_state_root=state_root.resolve(),
        import_package_ref_resolver=lambda *_args: _PACKAGE_REF,
        boottime_ns=lambda: 200,
        content_task_broker_process_factory=_BrokerProcessFactoryProbe(),
    )
    resolved = _resolved_direct_profile_v1()
    monkeypatch.setattr(engine._profile_resolver, "resolve", lambda _profile: resolved)
    monkeypatch.setattr(engine, "_preflight_resolved_v1", lambda *_args: None)
    monkeypatch.setattr(engine, "_current_process_identity_v1", lambda: (1234, 5678))
    monkeypatch.setattr(task_engine_adapter, "_read_boot_id_v1", lambda _path: task_input.host_boot_id)
    monkeypatch.setattr(_task_files, "_mkdir_exact_v1", _portable_mkdir_exact_v1)
    monkeypatch.setattr(_task_files, "_write_create_new_v1", _portable_write_create_new_v1)

    with pytest.raises(LocalLauncherFailure, match="broker_runtime_path_exists"):
        engine.launch_direct(
            OneShotDirectHostLaunchSpecV1(
                profile=profile,
                task_input=task_input,
                dispatch_ticket="A" * 43,
                server_labels=direct_one_shot_server_labels_v1(task_input, profile=profile),
            )
        )

    assert operation_directory.is_dir()
    assert list(operation_directory.iterdir()) == []


@pytest.mark.parametrize(
    "operation_kind, expected_secret_ids",
    [
        (ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING, ["postgres_import_build_service_credentials"]),
        (
            ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD,
            ["postgres_import_build_service_credentials", "qdrant_writer_jwt"],
        ),
    ],
)
def test_direct_secret_projection_is_operation_specific(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation_kind: ImportBuildOperationKindV1,
    expected_secret_ids: list[str],
) -> None:
    """导入只读取静态凭据；构建读取按实际 UID/GID 保存的写入凭据。"""

    profiles = (
        _profiles.ResolvedSecretFileV1(  # noqa: SLF001
            secret_id="postgres_import_build_service_credentials",
            storage_class="host_static",
            host_path="/etc/lyraflock-kb/secrets/postgres_import_build_service_credentials",
            container_path="/run/secrets/postgres_import_build_service_credentials",
            format_code="libpq_uri_utf8_single_line",
            scope_field=None,
        ),
        _profiles.ResolvedSecretFileV1(  # noqa: SLF001
            secret_id="qdrant_writer_jwt",
            storage_class="operation_scoped_tmpfs",
            host_path="/run/lyraflock-kb/secrets/<operation_ref>/qdrant_writer_jwt",
            container_path="/run/secrets/qdrant_writer_jwt",
            format_code="jwt_compact_ascii",
            scope_field="operation_ref",
        ),
    )
    resolved = replace(
        _resolved_profile_v1(),
        uid=10020,
        gid=10100,
        consumed_secret_profiles=profiles,
    )
    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference="example.invalid/project@" + _DIGEST_A,
        project_image_manifest_digest=_DIGEST_A,
        import_package_ref_resolver=lambda *_args: _PACKAGE_REF,
    )
    read_owners: dict[str, tuple[int, int]] = {}

    def read_secret(path: Path, *, owner_uid: int, owner_gid: int, **_kwargs: object) -> bytes:
        """记录调用处选择的真实身份，不执行密码或文件校验替身。"""
        read_owners[path.name] = (owner_uid, owner_gid)
        return b"secret"

    monkeypatch.setattr(_task_files, "_read_owned_file_v1", read_secret)
    monkeypatch.setattr(_task_files, "_write_create_new_v1", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(os, "chown", lambda *_args: None, raising=False)
    monkeypatch.setattr(task_engine_adapter, "_require_secret_file_v1", lambda *_args, **_kwargs: None)
    runtime_files: list[Path] = []

    mounts = engine._stage_direct_secrets_v1(  # noqa: SLF001
        _direct_task_input_v1(operation_kind),
        resolved,
        tmp_path,
        runtime_files,
    )

    assert [path.name.removeprefix("secret-") for path in runtime_files] == expected_secret_ids
    assert [Path(target).name for _source, target, _writable in mounts] == expected_secret_ids
    assert read_owners == {
        name: (0, 0) if name == "postgres_import_build_service_credentials" else (10020, 10100)
        for name in expected_secret_ids
    }


class _PreflightProbe:
    """记录解析、宿主复核与固定 Docker 命令。"""

    def __init__(
        self,
        *,
        failed_network: str | None = None,
        image_inspection: object | None = None,
    ) -> None:
        self.failed_network = failed_network
        self.image_inspection = image_inspection
        self.resolve_calls = 0
        self.host_checks: list[OneShotProducerProfileV1] = []
        self.commands: list[tuple[tuple[str, ...], int, bool]] = []

    def resolve(
        self,
        _profile: OneShotProducerProfileV1,
    ) -> _profiles.ResolvedProducerV1:  # noqa: SLF001
        """返回固定解析结果并累计 resolver 调用数。"""

        self.resolve_calls += 1
        return _resolved_profile_v1()

    def verify_host(self, profile: OneShotProducerProfileV1) -> None:
        """代替需要 root 文件系统的宿主能力复核。"""

        self.host_checks.append(profile)

    def run(
        self,
        arguments: Sequence[str],
        timeout_seconds: int,
        check: bool,
    ) -> subprocess.CompletedProcess[str]:
        """模拟镜像与网络 inspect，并保留精确 argv。"""

        command = tuple(arguments)
        self.commands.append((command, timeout_seconds, check))
        if command[1:3] == ("image", "inspect"):
            inspection = self.image_inspection
            if inspection is None:
                inspection = [
                    {
                        "Architecture": "amd64",
                        "Id": _DIGEST_B,
                        "Os": "linux",
                        "RepoDigests": [_IMAGE_REFERENCE],
                    }
                ]
            stdout = json.dumps(inspection)
            return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")
        returncode = int(command[-1] == self.failed_network)
        return subprocess.CompletedProcess(command, returncode, stdout="", stderr="")


def _engine_v1(
    monkeypatch: pytest.MonkeyPatch,
    probe: _PreflightProbe,
) -> PosixDockerOneShotHostTaskEngineV1:
    """构造仅屏蔽宿主 root 文件验证、保留 Docker 校验逻辑的引擎。"""

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference="example.invalid/project@" + _DIGEST_A,
        project_image_manifest_digest=_DIGEST_A,
        command_runner=probe.run,
    )
    monkeypatch.setattr(engine._profile_resolver, "resolve", probe.resolve)
    monkeypatch.setattr(engine, "_verify_engine_capability_v1", probe.verify_host)
    return engine


def _expected_commands_v1() -> list[tuple[tuple[str, ...], int, bool]]:
    """返回成功预检必须执行的镜像与网络固定命令。"""

    docker = str(Path("/usr/bin/docker"))
    return [
        ((docker, "image", "inspect", _IMAGE_REFERENCE), 30, False),
        ((docker, "network", "inspect", "knowledge_data"), 30, False),
        ((docker, "network", "inspect", "knowledge_aux"), 30, False),
    ]


def test_component_image_reference_is_normalized_to_repository_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """component tag 只用于取 repository，运行引用精确绑定 platform manifest。"""

    engine = _engine_v1(monkeypatch, _PreflightProbe())

    reference = engine._profile_resolver._resolve_image_reference_v1(  # noqa: SLF001
        {
            "artifact": {
                "linux_amd64_manifest_digest": _DIGEST_A,
                "reference": "registry.example:5000/platform/postgres:18.6-bookworm",
            },
            "identity_code": "postgresql-control-18.6",
            "identity_kind": "component",
        }
    )

    assert reference == "registry.example:5000/platform/postgres@" + _DIGEST_A


def test_preflight_resolves_profile_once_and_preserves_all_docker_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """公开预检只解析一次，且镜像和全部网络命令不减少。"""

    profile = _profile_v1()
    probe = _PreflightProbe()
    engine = _engine_v1(monkeypatch, probe)

    engine.preflight(profile)

    assert probe.resolve_calls == 1
    assert probe.host_checks == [profile]
    assert probe.commands == _expected_commands_v1()


@pytest.mark.parametrize("image_available", (True, False))
def test_deletion_preclaim_only_requires_selected_leaf_runtime(
    monkeypatch: pytest.MonkeyPatch, image_available: bool,
) -> None:
    """本地清理不依赖未使用的应用或数据库配置；实际选中镜像缺失仍在领取前失败。"""
    from knowledge_base.domain.governance.deletion_claim import DeletionClaimInspectionV1

    profile = replace(_profile_v1(), task_type=OutboxTaskTypeV1.DELETION,
                      task_result_profile_id="deletion", maximum_runtime_seconds=7200)
    probe = _PreflightProbe(image_inspection=None if image_available else [])
    engine = _engine_v1(monkeypatch, probe)
    selected: list[str] = []

    def resolve(_profile: OneShotProducerProfileV1, *, deletion_leaf: str) -> _profiles.ResolvedProducerV1:
        if deletion_leaf != "local":
            raise ValueError("unrelated runtime unavailable")
        selected.append(deletion_leaf)
        return replace(_resolved_profile_v1(), deletion_leaf=deletion_leaf)

    monkeypatch.setattr(engine._profile_resolver, "resolve", resolve)
    payload = {
        "space_ref": _SPACE_REF, "obligation_ref": _OUTBOX_REF, "target_kind": "writer_credential",
        "target_ref": _ATTEMPT_REF, "due_at": "2026-01-01T00:00:00.000000Z",
        "server_claim_context": {
            "schema_version": 1, "space_ref": _SPACE_REF, "obligation_ref": _OUTBOX_REF,
            "operation_ref": _INVOCATION_REF, "trigger_object_kind": "build_attempt",
            "trigger_object_ref": _ATTEMPT_REF, "target_kind": "writer_credential", "target_ref": _ATTEMPT_REF,
        },
    }
    inspection = DeletionClaimInspectionV1(
        _OUTBOX_REF, _INVOCATION_REF, _SPACE_REF, profile.task_type.value, 0,
        datetime(2026, 1, 1, tzinfo=UTC), canonical_json_bytes_v1(payload),
    )
    engine.preflight(profile)
    assert selected == [] and probe.commands == []
    if image_available:
        engine.verify_deletion_claim(inspection, profile=profile)
    else:
        with pytest.raises(LocalLauncherFailure, match="task_producer_artifact_unavailable"):
            engine.verify_deletion_claim(inspection, profile=profile)
    assert selected == ["local"]


@pytest.mark.parametrize("host_valid", (False, True))
def test_reconcile_preflight_requires_host_but_not_new_producer_inputs(
    monkeypatch: pytest.MonkeyPatch, host_valid: bool,
) -> None:
    """政策、密钥或新镜像缺失不能阻断原任务对账；宿主身份失败仍拒绝发票据。"""
    profile, probe = _profile_v1(), _PreflightProbe()
    engine = _engine_v1(monkeypatch, probe)
    checked: list[OneShotProducerProfileV1] = []

    def verify_host(actual: OneShotProducerProfileV1) -> None:
        checked.append(actual)
        if not host_valid:
            raise LocalLauncherFailure("task_host_capability_unavailable")

    monkeypatch.setattr(engine, "_verify_observation_capability_v1", verify_host)
    if host_valid:
        engine.preflight(profile, dispatch_mode=OneShotDispatchModeV1.RECONCILE_ONLY)
    else:
        with pytest.raises(LocalLauncherFailure, match="task_host_capability_unavailable"):
            engine.preflight(profile, dispatch_mode=OneShotDispatchModeV1.RECONCILE_ONLY)
    assert checked == [profile]
    assert probe.resolve_calls == 0 and probe.commands == [] and probe.host_checks == []


@pytest.mark.parametrize("projected", (False, True))
@pytest.mark.parametrize("failure", (None, FileNotFoundError, PermissionError))
def test_preflight_checks_declared_static_mounts_before_any_docker_call(
    monkeypatch: pytest.MonkeyPatch, projected: bool, failure: type[OSError] | None,
) -> None:
    """新增静态声明自动进入领取前校验，隔离来源不二次映射，动态控制目录留待启动创建。"""
    probe = _PreflightProbe()
    engine = _engine_v1(monkeypatch, probe)
    target = "/etc/lyraflock-kb/extra-static-input.json"
    dynamic = "/run/lyraflock-kb/control"
    source = "/srv/isolated/config/extra-static-input.json" if projected else target
    dynamic_source = "/srv/isolated/runtime/<outbox_ref>/control"
    resolved = replace(
        _resolved_profile_v1(),
        read_only_mounts=(target, dynamic) if projected else (target, dynamic_source),
        read_write_mounts=("/srv/lyraflock-kb/existing-output",),
        evaluation_mount_sources={target: source, dynamic: dynamic_source} if projected else None,
    )
    monkeypatch.setattr(engine._profile_resolver, "resolve", lambda _profile: resolved)
    checked: list[Path] = []

    def verify(path: Path, **_arguments: object) -> None:
        checked.append(path)
        if failure is not None:
            raise failure("static input unavailable")

    monkeypatch.setattr(_task_files, "_verify_root_anchored_mount_source_v1", verify)
    if failure is not None:
        with pytest.raises(LocalLauncherFailure, match="task_mount_capability_unavailable") as caught:
            engine.preflight(_profile_v1())
        assert isinstance(caught.value.__cause__, failure)
        assert checked == [Path(source)] and probe.commands == []
    else:
        engine.preflight(_profile_v1())
        assert checked == [Path(source), Path("/srv/lyraflock-kb/existing-output")]
        assert probe.commands == _expected_commands_v1()
        assert engine._configured_mounts_v1(resolved, values={"outbox_ref": _OUTBOX_REF}) == (  # noqa: SLF001
            (Path(source), target, False),
            (Path(dynamic_source.replace("<outbox_ref>", _OUTBOX_REF)),
             dynamic if projected else dynamic_source.replace("<outbox_ref>", _OUTBOX_REF), False),
            (Path("/srv/lyraflock-kb/existing-output"), "/srv/lyraflock-kb/existing-output", True),
        )


def test_launch_resolves_profile_once_before_unchanged_duplicate_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """launch 复用同次解析结果，并保持预检后重复实例失败语义。"""

    profile = _profile_v1()
    probe = _PreflightProbe()
    engine = _engine_v1(monkeypatch, probe)
    monkeypatch.setattr(engine, "_instances", {_OUTBOX_REF: object()})
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    spec = cast(
        OneShotHostLaunchSpecV1,
        SimpleNamespace(
            profile=profile,
            task_input=SimpleNamespace(outbox_ref=_OUTBOX_REF),
            launcher_invocation_ref=_INVOCATION_REF,
        ),
    )

    with pytest.raises(LocalLauncherFailure) as failure:
        engine.launch(spec)

    assert failure.value.failure_code == "broker_duplicate_active_instance"
    assert probe.resolve_calls == 1
    assert probe.host_checks == [profile]
    assert probe.commands == _expected_commands_v1()


def test_preflight_network_failure_keeps_code_and_stops_after_failed_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """网络预检失败时返回对应能力错误码，命令按序执行并止于失败点。"""

    profile = _profile_v1()
    probe = _PreflightProbe(failed_network="knowledge_data")
    engine = _engine_v1(monkeypatch, probe)

    with pytest.raises(LocalLauncherFailure) as failure:
        engine.preflight(profile)

    assert failure.value.failure_code == "task_network_capability_unavailable:kb-qdrant-control-once"
    assert probe.resolve_calls == 1
    assert probe.host_checks == [profile]
    assert probe.commands == _expected_commands_v1()[:2]


@pytest.mark.parametrize(
    "image_inspection",
    [
        [{"Architecture": "amd64", "Os": "linux", "RepoDigests": [_IMAGE_REFERENCE]}],
        [
            {
                "Architecture": "amd64",
                "Id": _DIGEST_B,
                "Os": "windows",
                "RepoDigests": [_IMAGE_REFERENCE],
            }
        ],
    ],
    ids=["missing-image-id", "wrong-operating-system"],
)
def test_preflight_maps_local_image_identity_mismatch_to_stable_failure(
    monkeypatch: pytest.MonkeyPatch,
    image_inspection: object,
) -> None:
    """本机镜像身份校验失败时返回 task producer 制品错误，且不执行后续命令。"""

    profile = _profile_v1()
    probe = _PreflightProbe(image_inspection=image_inspection)
    engine = _engine_v1(monkeypatch, probe)

    with pytest.raises(LocalLauncherFailure) as failure:
        engine.preflight(profile)

    assert failure.value.failure_code == "task_producer_artifact_unavailable"
    assert probe.commands == _expected_commands_v1()[:1]


@pytest.mark.parametrize(
    "mounts",
    [
        (),
        ((Path("/run/lyraflock-kb/secrets/observer"), "/run/secrets/qdrant_authoritative_observer_jwt", True),),
        (
            (
                Path("/etc/lyraflock-kb/secrets/qdrant_management_api_key"),
                "/run/secrets/renamed_observer_key",
                False,
            ),
            (
                Path("/run/lyraflock-kb/secrets/observer"),
                "/run/secrets/qdrant_authoritative_observer_jwt",
                False,
            ),
        ),
        (
            (
                Path("/run/lyraflock-kb/secrets/observer"),
                "/run/secrets/qdrant_authoritative_observer_jwt",
                False,
            ),
            (
                Path("/run/lyraflock-kb/secrets/other"),
                "/run/secrets/qdrant_management_api_key",
                False,
            ),
        ),
    ],
    ids=["missing-observer", "writable-observer", "management-source", "management-target"],
)
def test_authoritative_observer_mount_contract_rejects_every_management_key_path(
    mounts: tuple[tuple[Path, str, bool], ...],
) -> None:
    """observer Docker 挂载计划必须只有只读短期 JWT，管理密钥改名也不能进入。"""

    with pytest.raises(
        LocalLauncherFailure,
        match="task_authoritative_observation_secret_separation_failed",
    ):
        task_engine_adapter._require_qdrant_observer_mount_separation_v1(mounts)  # noqa: SLF001

    task_engine_adapter._require_qdrant_observer_mount_separation_v1(  # noqa: SLF001
        (
            (
                Path("/run/lyraflock-kb/secrets/observer"),
                "/run/secrets/qdrant_authoritative_observer_jwt",
                False,
            ),
        )
    )


@pytest.mark.parametrize(
    ("artifact_kind", "identity_case", "accepted"),
    (
        ("observer-jwt", "root-pre-chown", True),
        ("observer-probe", "root-pre-chown", True),
        ("regular-consumed", "root-pre-chown", True),
        ("observer-jwt", "other-owner", False),
        ("observer-probe", "linked", False),
        ("regular-consumed", "mode-drift", False),
    ),
)
def test_persisted_owner_cleans_only_exact_pre_chown_secret_artifacts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    artifact_kind: str,
    identity_case: str,
    accepted: bool,
) -> None:
    """既有 owner 接纳 root 创建后 chown 前的精确叶，仍拒绝属主、链接或权限漂移。"""

    directory = tmp_path / "owned-runtime"
    directory.mkdir(mode=0o700)
    leaf_name = {
        "observer-jwt": "qdrant_authoritative_observer_jwt",
        "observer-probe": "qdrant_writer_jwt",
        "regular-consumed": "qdrant_writer_jwt",
    }[artifact_kind]
    leaf = directory / leaf_name
    leaf.write_bytes(b"sealed-secret")
    target_owner = (10032, 10100)
    leaf_owner = (0, 0) if identity_case == "root-pre-chown" else target_owner
    leaf_mode = 0o600 if identity_case == "mode-drift" else 0o400
    leaf_links = 2 if identity_case == "linked" else 1
    if identity_case == "other-owner":
        leaf_owner = (2000, 2000)
    real_lstat = os.lstat
    real_stat = os.stat
    directory_identity = real_lstat(directory)

    def controlled_stat(
        path: str | os.PathLike[str], *, dir_fd: int | None = None, follow_symlinks: bool = True,
    ) -> os.stat_result:
        """父 FD 读取也投影同一精确目录身份，保留真实文件标识和其他路径的观察。"""
        details = real_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        if dir_fd is not None and os.path.samestat(details, directory_identity):
            fields = list(details)
            fields[stat.ST_MODE], fields[stat.ST_UID], fields[stat.ST_GID] = stat.S_IFDIR | 0o700, 0, 0
            attributes = {
                name: getattr(details, name)
                for name in dir(details)
                if name.startswith("st_") and name not in {"st_mode", "st_uid", "st_gid"}
            }
            return os.stat_result(fields, attributes)
        return details

    def controlled_lstat(path: str | os.PathLike[str]) -> os.stat_result:
        selected = Path(path)
        details = real_lstat(path)
        if selected == directory:
            mode, uid, gid, links = stat.S_IFDIR | 0o700, 0, 0, 1
        elif selected == leaf:
            mode, uid, gid, links = stat.S_IFREG | leaf_mode, *leaf_owner, leaf_links
        else:
            return details
        # 保留真实 inode、设备号及时间字段，让路径与父 FD 观察仍能核对同一对象。
        fields = list(details)
        fields[stat.ST_MODE], fields[stat.ST_UID], fields[stat.ST_GID], fields[stat.ST_NLINK] = mode, uid, gid, links
        attributes = {
            name: getattr(details, name)
            for name in dir(details)
            if name.startswith("st_") and name not in {"st_mode", "st_uid", "st_gid", "st_nlink"}
        }
        return os.stat_result(fields, attributes)

    monkeypatch.setattr(os, "lstat", controlled_lstat)
    monkeypatch.setattr(os, "stat", controlled_stat)
    monkeypatch.setattr(_task_files, "_fsync_directory_path_v1", lambda _path: None)

    def cleanup() -> None:
        if artifact_kind == "observer-jwt":
            task_engine_adapter._unlink_exact_runtime_file_v1(  # noqa: SLF001
                leaf,
                owner_pairs=frozenset({(0, 0), target_owner}),
                mode=0o400,
            )
        elif artifact_kind == "observer-probe":
            task_engine_adapter._cleanup_exact_observer_directory_v1(  # noqa: SLF001
                directory,
                owner_pairs=frozenset({(0, 0)}),
                members=((leaf_name, frozenset({(0, 0), target_owner}), 0o400),),
            )
        else:
            task_engine_adapter._cleanup_secret_directory_v1(  # noqa: SLF001
                directory,
                secret_ids=(leaf_name,),
                owner_uid=target_owner[0],
                owner_gid=target_owner[1],
            )

    if accepted:
        cleanup()
        assert not leaf.exists()
        assert directory.exists() is (artifact_kind == "observer-jwt")
    else:
        with pytest.raises(LocalLauncherFailure):
            cleanup()
        assert leaf.read_bytes() == b"sealed-secret"
        assert directory.exists()


@pytest.mark.parametrize("deletion_leaf", [None, "local", "application"])
def test_created_container_inspect_requires_absolute_runner_and_exact_no_gpu_profile(
    deletion_leaf: str | None,
) -> None:
    """创建、附加网络和回读同用实际计划，保持无网络清理及无 GPU、绝对运行入口约束。"""

    runner = docker_drivers.registered_one_shot_docker_drivers_v1()[OutboxTaskTypeV1.QDRANT_CONTROL].entrypoint
    resolved = _profiles.ResolvedProducerV1(  # noqa: SLF001
        image_reference=_IMAGE_REFERENCE,
        entrypoint=runner,
        uid=10033,
        gid=10100,
        cpu_limit="1",
        memory_limit="1GiB",
        pids_limit=128,
        maximum_runtime_seconds=900,
        network_addresses=() if deletion_leaf else (("knowledge_data", "172.30.1.81"),),
        deletion_leaf=deletion_leaf,
        read_only_mounts=(),
        read_write_mounts=(),
        secret_ids=(),
        request_mount=None,
        tmpfs_mounts=_hardened_temporary_tmpfs_v1(
            size_mib=256,
            uid=10033,
            gid=10100,
        ),
        environment=(),
    )
    labels = {field_name: "locked" for field_name in ONE_SHOT_SERVER_LABEL_FIELDS_V1}
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    spec = cast(
        OneShotHostLaunchSpecV1,
        SimpleNamespace(server_labels=labels),
    )
    mounts = (
        (
            Path("/run/lyraflock-kb/secrets/observer"),
            "/run/secrets/qdrant_authoritative_observer_jwt",
            False,
        ),
    )
    inspected_entrypoint = [runner[0]]

    def inspect_container(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        row = {
            "Id": "c" * 64,
            "Path": runner[0],
            "Args": [runner[1]],
            "Config": {
                "Image": _IMAGE_REFERENCE,
                "User": "10033:10100",
                "Entrypoint": inspected_entrypoint,
                "Cmd": [runner[1]],
                "Labels": labels,
                "Env": ["NVIDIA_VISIBLE_DEVICES=void"],
            },
            "State": {
                "Status": "created",
                "Running": False,
                "Pid": 0,
                "ExitCode": 0,
                "OOMKilled": False,
                "Error": "",
            },
            "HostConfig": {
                "AutoRemove": False,
                "ReadonlyRootfs": True,
                "Privileged": False,
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges"],
                "NanoCpus": 1_000_000_000,
                "Memory": 1 << 30,
                "PidsLimit": 128,
                "Init": True,
                "RestartPolicy": {"Name": "no", "MaximumRetryCount": 0},
                "LogConfig": {
                    "Type": "local",
                    "Config": {"max-size": "20m", "max-file": "5"},
                },
                "NetworkMode": "none" if deletion_leaf else "knowledge_data",
                "Runtime": "runc",
                "Tmpfs": {"/tmp": "rw,nodev,noexec,nosuid,size=256m,mode=0700,uid=10033,gid=10100"},
                "PortBindings": {},
                "Devices": [],
                "DeviceRequests": [],
            },
            "Mounts": [
                {
                    "Type": "bind",
                    "Source": str(mounts[0][0]),
                    "Destination": mounts[0][1],
                    "RW": False,
                    "Propagation": "rprivate",
                }
            ],
            "NetworkSettings": {
                "Networks": {"none": {"IPAMConfig": None, "IPAddress": ""}} if deletion_leaf else {
                    "knowledge_data": {
                        "IPAMConfig": {"IPv4Address": "172.30.1.81"},
                        "IPAddress": "",
                    }
                }
            },
        }
        return subprocess.CompletedProcess(
            arguments,
            0,
            stdout=json.dumps([row]),
            stderr="",
        )

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference=_IMAGE_REFERENCE,
        project_image_manifest_digest=_DIGEST_A,
        command_runner=inspect_container,
    )
    plan = engine._docker_container_spec_v1(spec, resolved, mounts).network_plan  # noqa: SLF001
    engine._connect_secondary_networks_v1("c" * 64, plan)  # noqa: SLF001
    engine._verify_created_v1("c" * 64, spec, resolved, mounts)  # noqa: SLF001

    inspected_entrypoint[:] = ["kbctl"]
    with pytest.raises(LocalLauncherFailure, match="broker_container_profile_mismatch"):
        engine._verify_created_v1("c" * 64, spec, resolved, mounts)  # noqa: SLF001


def _docker_network_inspect_runner_v1(
    row: dict[str, object],
) -> Callable[[Sequence[str], int, bool], subprocess.CompletedProcess[str]]:
    """把一个真实形态 inspect 对象包装成聚焦 Docker runner。"""

    def inspect_container(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(arguments, 0, json.dumps([row]), "")

    return inspect_container


@pytest.mark.parametrize(
    ("lifecycle", "status", "requested_address", "assigned_address", "accepted"),
    (
        (DockerContainerLifecycleV1.CREATED, "created", "172.30.1.81", "", True),
        (DockerContainerLifecycleV1.EXITED, "exited", "172.30.1.81", "", True),
        (DockerContainerLifecycleV1.RUNNING, "running", "172.30.1.81", "172.30.1.81", True),
        (DockerContainerLifecycleV1.CREATED, "created", "172.30.1.81", "172.30.1.81", False),
        (DockerContainerLifecycleV1.EXITED, "exited", "172.30.1.81", "172.30.1.81", False),
        (DockerContainerLifecycleV1.RUNNING, "running", "172.30.1.81", "", False),
        (DockerContainerLifecycleV1.EXITED, "running", "172.30.1.81", "172.30.1.81", False),
        (DockerContainerLifecycleV1.EXITED, "exited", "172.30.1.82", "", False),
    ),
)
def test_authoritative_network_check_uses_docker_lifecycle_address_semantics(
    lifecycle: DockerContainerLifecycleV1,
    status: str,
    requested_address: str,
    assigned_address: str,
    accepted: bool,
) -> None:
    """切网检查在创建/退出态读取请求地址，只在运行态要求实际地址。"""

    container_id = "c" * 64
    row: dict[str, object] = {
        "Id": container_id,
        "State": {"Status": status},
        "NetworkSettings": {
            "Networks": {
                "knowledge_data": {
                    "IPAMConfig": {"IPv4Address": requested_address},
                    "IPAddress": assigned_address,
                }
            }
        },
    }

    runner = _docker_network_inspect_runner_v1(row)
    network_addresses = (("knowledge_data", "172.30.1.81"),)
    if accepted:
        task_engine_adapter._require_container_networks_v1(  # noqa: SLF001
            runner,
            docker=Path("/usr/bin/docker"),
            container_id=container_id,
            expected=network_addresses,
            lifecycle=lifecycle,
        )
        assert task_engine_adapter._read_container_networks_v1(  # noqa: SLF001
            runner,
            docker=Path("/usr/bin/docker"),
            container_id=container_id,
            lifecycle=lifecycle,
        ) == dict(network_addresses)
    else:
        with pytest.raises(
            LocalLauncherFailure,
            match="^task_authoritative_observation_network_restore_failed$",
        ):
            task_engine_adapter._require_container_networks_v1(  # noqa: SLF001
                runner,
                docker=Path("/usr/bin/docker"),
                container_id=container_id,
                expected=network_addresses,
                lifecycle=lifecycle,
            )


@pytest.mark.parametrize("lifecycle", tuple(DockerContainerLifecycleV1))
def test_authoritative_network_check_requires_an_exact_empty_attachment_set(
    lifecycle: DockerContainerLifecycleV1,
) -> None:
    """切网空窗只接受精确空 Networks，不能把 network=none 当作已经完全断开。"""

    container_id = "c" * 64
    row: dict[str, object] = {
        "Id": container_id,
        "State": {"Status": lifecycle.value},
        "NetworkSettings": {"Networks": {}},
    }
    runner = _docker_network_inspect_runner_v1(row)

    task_engine_adapter._require_container_networks_v1(  # noqa: SLF001
        runner,
        docker=Path("/usr/bin/docker"),
        container_id=container_id,
        expected=(),
        lifecycle=lifecycle,
    )

    row["NetworkSettings"] = {
        "Networks": {"none": {"IPAMConfig": None, "IPAddress": ""}},
    }
    with pytest.raises(
        LocalLauncherFailure,
        match="^task_authoritative_observation_network_restore_failed$",
    ):
        task_engine_adapter._require_container_networks_v1(  # noqa: SLF001
            runner,
            docker=Path("/usr/bin/docker"),
            container_id=container_id,
            expected=(),
            lifecycle=lifecycle,
        )

def test_recovery_keeps_original_project_image_and_uses_current_observer_image(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """任务配置不变时恢复原完整身份；安装合同和镜像更新不改写原输入，错配置仍拒绝。"""
    calls: list[tuple[str, ...]] = []
    image_id = "sha256:" + "d" * 64
    actual_image_id = image_id
    labels: dict[str, str] = {}

    def read_docker(
        arguments: Sequence[str], _timeout: int, _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        calls.append(command)
        value: list[dict[str, object]]
        if command[1:3] == ("image", "inspect"):
            assert command[3] == _IMAGE_REFERENCE
            value = [{"Id": image_id, "Os": "linux", "Architecture": "amd64", "RepoDigests": [_IMAGE_REFERENCE]}]
        else:
            assert command[1:] == ("inspect", "c" * 64)
            value = [{"Id": "c" * 64, "Image": actual_image_id,
                      "Config": {"Image": _IMAGE_REFERENCE, "Labels": labels},
                      "State": {"Status": "exited"},
                      "NetworkSettings": {"Networks": {_QDRANT_CONTROL_NETWORK[0]: {
                          "IPAMConfig": {"IPv4Address": _QDRANT_CONTROL_NETWORK[1]}, "IPAddress": "",
                      }}}}]
        return subprocess.CompletedProcess(command, 0, json.dumps(value), "")

    fixture = _regular_recovery_fixture_v1(
        tmp_path, command_runner=read_docker, publish_intent=True, publish_sidecar=True,
    )
    profile = replace(fixture.profile, locked_profile_canonical_bytes=canonical_json_bytes_v1({
        "producer_artifact_identity": {
            "identity_kind": "derived_binding", "identity_code": "knowledge-project-service-image-digest",
        },
    }))
    current_image = "example.invalid/worker@" + _DIGEST_B
    current = replace(fixture.resolved, image_reference=current_image)
    engine = fixture.engine
    engine._baseline = replace(engine._baseline, candidate_lock_digest=_DIGEST_B, version_manifest_digest=_DIGEST_A)
    engine._project_image_reference = current_image  # noqa: SLF001 - 模拟合同相同但已安装新镜像的 launcher
    monkeypatch.setattr(engine._profile_resolver, "resolve", lambda _profile: current)
    monkeypatch.setattr(_task_files, "_read_root_file_v1", lambda path, *_args, **_kwargs: path.read_bytes())
    monkeypatch.setattr(task_engine_adapter, "_require_result_directory_v1", _portable_result_directory_v1)
    def require_sidecar(path: Path, container_id: str, **_deployment: object) -> None:
        assert path.read_bytes() == (container_id + "\n").encode("ascii")

    monkeypatch.setattr(engine, "_require_bound_direct_recovery_container_id_v1", require_sidecar)
    query = replace(fixture.query, profile=profile)
    labels.update(one_shot_server_labels_v1(
        fixture.task_input, profile=profile, launcher_invocation_ref=_INVOCATION_REF,
    ))
    preserved = {path: path.read_bytes() for path in (
        fixture.owner_path, fixture.intent_path, fixture.sidecar_path,
        fixture.instance.input_path, fixture.instance.producer_context_path,
    ) if path is not None}
    with pytest.raises(LocalLauncherFailure, match="^broker_reconcile_identity_ambiguous$"):
        engine._recover_instance_v1(replace(query, dispatch_mode=OneShotDispatchModeV1.LAUNCH_ONCE))  # noqa: SLF001
    recovered = engine._recover_instance_v1(query)  # noqa: SLF001
    assert recovered is not None and recovered.image_reference == _IMAGE_REFERENCE
    assert engine._resolve_instance_profile_v1(recovered).image_reference == _IMAGE_REFERENCE  # noqa: SLF001
    engine._require_producer_recovery_owner_v1(recovered, allow_absent=False)  # noqa: SLF001
    observer_resolved = engine._resolve_task_profile_v1(profile, fixture.task_input)  # noqa: SLF001
    observer = engine._authoritative_observer_docker_spec_v1(  # noqa: SLF001
        task_input=fixture.task_input, profile=profile, launcher_invocation_ref=_INVOCATION_REF,
        observer_ref="f" * 32, resolved=observer_resolved, mounts=(),
    )
    assert observer.image_reference == current_image
    owner = _records.AuthoritativeObserverOwnerV1(  # noqa: SLF001
        observer_ref="f" * 32, outbox_ref=_OUTBOX_REF, operation_ref=_OPERATION_REF,
        attempt_count=fixture.task_input.attempt_count, launcher_invocation_ref=_INVOCATION_REF,
        host_boot_id=fixture.task_input.host_boot_id, owner_pid=17, owner_starttime_ticks=42,
        action_code="collection_delete", observer_uid=current.uid, observer_gid=current.gid,
        producer_container_id=recovered.container_id, producer_image_reference=recovered.image_reference,
        producer_labels=labels, observer_image_reference=current_image,
        observer_labels={**labels, _records._AUTHORITATIVE_OBSERVER_LABEL_KEY_V1: "f" * 32},  # noqa: SLF001
        network_addresses=current.network_addresses,
    )
    # 实际 finally 使用的同一恢复步骤必须回核原 producer image，不能把当前 observer image 写回原来源。
    engine._restore_authoritative_producer_networks_v1(owner)  # noqa: SLF001
    assert all(command[1] in {"inspect", "image"} for command in calls)
    original_owner = fixture.owner_path.read_bytes()
    fixture.owner_path.unlink()
    before_missing_owner = len(calls)
    with pytest.raises(LocalLauncherFailure, match="^task_authoritative_observation_cleanup_failed$"):
        engine._restore_authoritative_producer_networks_v1(owner)  # noqa: SLF001
    assert len(calls) == before_missing_owner
    fixture.owner_path.write_bytes(original_owner)
    actual_image_id = _DIGEST_B
    with pytest.raises(LocalLauncherFailure, match="^broker_reconcile_identity_ambiguous$"):
        engine._restore_authoritative_producer_networks_v1(owner)  # noqa: SLF001
    with pytest.raises(LocalLauncherFailure, match="^broker_reconcile_identity_ambiguous$"):
        engine._recover_instance_v1(query)  # noqa: SLF001
    actual_image_id = image_id
    before_mismatch = len(calls)
    with pytest.raises(LocalLauncherFailure, match="^broker_reconcile_identity_ambiguous$"):
        engine._recover_instance_v1(replace(query, profile=replace(profile, producer_profile_digest=_DIGEST_A)))  # noqa: SLF001
    assert len(calls) == before_mismatch
    original_input = fixture.instance.input_path.read_bytes()
    changed_input = json.loads(original_input)
    changed_input["operation_ref"] = _VERSION_REF
    fixture.instance.input_path.write_bytes(canonical_json_bytes_v1(changed_input))
    with pytest.raises(LocalLauncherFailure, match="^broker_reconcile_identity_ambiguous$"):
        engine._recover_instance_v1(query)  # noqa: SLF001
    fixture.instance.input_path.write_bytes(original_input)
    assert {path: path.read_bytes() for path in preserved} == preserved
