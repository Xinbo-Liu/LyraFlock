"""部署路径保持生产默认值，并将隔离文件与已有输入摘要绑定到同一运行。"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import cast

import pytest

from agent_contracts.deployment.clamav import CLAMAV_SCANNER_GID_V1, CLAMAV_SCANNER_UID_V1
from agent_contracts.deployment.runtime_layout import (
    CONTAINER_APPLICATION_ROOT,
    EVALUATION_EXECUTION_GID_V1,
    EVALUATION_EXECUTION_UID_V1,
    HOST_BUSCTL_EXECUTABLE_PATH,
    HOST_CONTROL_SECURE_PATH_V1,
    HOST_DOCKER_EXECUTABLE_PATH,
    HOST_FINDMNT_EXECUTABLE_PATH,
    HOST_GROUPADD_EXECUTABLE_PATH,
    HOST_JOURNALCTL_EXECUTABLE_PATH,
    HOST_MOUNT_EXECUTABLE_PATH,
    HOST_MOUNTPOINT_EXECUTABLE_PATH,
    HOST_NOLOGIN_SHELL_PATH,
    HOST_NVIDIA_CTK_EXECUTABLE_PATH,
    HOST_PYTHON312_EXECUTABLE_PATH,
    HOST_RUNUSER_EXECUTABLE_PATH,
    HOST_SUDO_EXECUTABLE_PATH,
    HOST_SYSTEMCTL_EXECUTABLE_PATH,
    HOST_SYSTEMD_ANALYZE_EXECUTABLE_PATH,
    HOST_SYSTEMD_ESCAPE_EXECUTABLE_PATH,
    HOST_SYSTEMD_TMPFILES_EXECUTABLE_PATH,
    HOST_UMOUNT_EXECUTABLE_PATH,
    HOST_USERADD_EXECUTABLE_PATH,
    HOST_USERMOD_EXECUTABLE_PATH,
    HOST_VISUDO_EXECUTABLE_PATH,
    KNOWLEDGE_ACCESS_CHANGE_RECORD_ROOT_PATH,
    KNOWLEDGE_APPLICATION_BINDING_PATH,
    KNOWLEDGE_APPLICATION_HOST_OBSERVATION_PATH,
    KNOWLEDGE_APPLICATION_PRODUCER_RESULT_PATH,
    KNOWLEDGE_APPLICATION_READER_PATH,
    KNOWLEDGE_AUTHORITATIVE_OBSERVATION_REQUEST_PATH,
    KNOWLEDGE_BINDING_PROBE_PATH,
    KNOWLEDGE_BINDING_RECORD_ROOT_PATH,
    KNOWLEDGE_BUILD_FINALIZATION_TOKENIZER_BINDING_PATH,
    KNOWLEDGE_BUILD_STAGING_ROOT_PATH,
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_CANONICAL_ROOT_PATH,
    KNOWLEDGE_DOCLING_RUNTIME_VERIFICATION_RECORD_PATH,
    KNOWLEDGE_DOCUMENT_PARSER_SOCKET_ROOT_PATH,
    KNOWLEDGE_DOCUMENT_PROCESSING_RUNTIME_BINDING_PATH,
    KNOWLEDGE_EVALUATION_POLICY_PATH,
    KNOWLEDGE_IMPORT_BUILD_TASK_INPUT_PATH,
    KNOWLEDGE_INBOX_ROOT_PATH,
    KNOWLEDGE_KBCTL_CONTEXT_ROOT_PATH,
    KNOWLEDGE_KBCTL_LAUNCH_PATH,
    KNOWLEDGE_MODEL_ROOT_PATH,
    KNOWLEDGE_ONE_SHOT_INPUT_PATH,
    KNOWLEDGE_PRODUCED_SECRET_ROOT_PATH,
    KNOWLEDGE_PRODUCER_CONTEXT_PATH,
    KNOWLEDGE_REQUEST_TARGET_PATH,
    KNOWLEDGE_RESTORE_ROOT_PATH,
    KNOWLEDGE_RUNTIME_ISOLATED_RELATIVE_ROOT,
    KNOWLEDGE_SECRET_TMPFS_ROOT_PATH,
    KNOWLEDGE_SERVICE_GID_V1,
    KNOWLEDGE_SFTP_BINDING_PATH,
    KNOWLEDGE_STATE_ROOT_PATH,
    KNOWLEDGE_STORAGE_CAPACITY_PATH,
    KNOWLEDGE_TASK_BROKER_ROOT_PATH,
    KNOWLEDGE_TASK_RESULT_ROOT_PATH,
    KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH,
    LOCAL_STATE_PATH,
    RUNTIME_GID,
    RUNTIME_UID,
)
from knowledge_base.adapters.evaluation.control_channel import EVALUATION_CONTROL_DIRECTORY_V1
from knowledge_base.adapters.execution import deployment_paths as paths_module
from knowledge_base.adapters.execution import task_runtime_files as _task_files
from knowledge_base.adapters.execution.deployment_paths import (
    PRODUCTION_DEPLOYMENT_PATHS_V1,
    DeploymentPathsV1,
    bind_isolated_deployment_paths_v1,
)
from knowledge_base.domain.build.build_broker import (
    IMPORT_BUILD_WORKER_GID_V1,
    IMPORT_BUILD_WORKER_UID_V1,
)
from knowledge_base.domain.governance.access_change import (
    ACCESS_CHANGE_PUBLISH_TASK_GID_V1,
    ACCESS_CHANGE_PUBLISH_TASK_UID_V1,
)
from knowledge_base.domain.governance.outbox import QDRANT_SNAPSHOT_TASK_GID_V1, QDRANT_SNAPSHOT_TASK_UID_V1
from knowledge_base.domain.import_processing.document_parser import DOCUMENT_PARSER_GID_V1, DOCUMENT_PARSER_UID_V1
from tests.repository_test_support import REPOSITORY_ROOT
from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES
from tests.unit.host_runtime.knowledge_base.execution._deployment_paths_test_support import (
    _RUN_REF,
    isolated_paths,
)

__all__ = ["isolated_paths"]


@pytest.mark.requires_root
@pytest.mark.skipif(os.name != "posix" or getattr(os, "geteuid", lambda: -1)() != 0, reason="需要 POSIX root")
def test_two_import_hosts_share_build_and_exclude_backup(monkeypatch: pytest.MonkeyPatch) -> None:
    """真实内核允许两个导入与一次构建并行，持有任一租约期间备份无法获得宿主独占锁。"""
    import fcntl
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from knowledge_base.adapters.execution import linux_launcher as launcher
    from knowledge_base.adapters.execution.linux_launcher import hold_control_container_slot_v1
    from knowledge_base.application.control.local_launcher import build_local_command_plan_v1
    from knowledge_base.domain.execution.local_launcher import LocalCommandPlanV1
    from knowledge_base.domain.execution.service_endpoints import ImportProcessingSlotV1

    def plan(command: str) -> LocalCommandPlanV1:
        return build_local_command_plan_v1(("internal", command, "--operation-ref", _RUN_REF))

    with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
        root = Path(temporary)
        (root / "runs" / _RUN_REF).mkdir(parents=True, mode=0o700)
        with bind_isolated_deployment_paths_v1(
            approved_test_root=root, run_ref=_RUN_REF, instance_resources=WORKBENCH_RESOURCES,
        ) as paths:
            context = paths.host_path(Path(KNOWLEDGE_KBCTL_CONTEXT_ROOT_PATH))
            context.mkdir(parents=True, mode=0o700)
            with (hold_control_container_slot_v1(paths, plan("process-import-package")) as first,
                  hold_control_container_slot_v1(paths, plan("process-import-package")) as second,
                  hold_control_container_slot_v1(paths, plan("process-knowledge-version-build")) as build):
                assert (first, second, build) == (ImportProcessingSlotV1.FIRST, ImportProcessingSlotV1.SECOND, None)
                maintenance = build_local_command_plan_v1((
                    "internal", "run-due", "--task-set", "qdrant-control", "--reconcile-result-unknown",
                ))
                with monkeypatch.context() as check:
                    def should_not_wait(_duration: float) -> None:
                        pytest.fail("Qdrant 维护地址被构建或上传占用")

                    from knowledge_base.adapters.execution import linux_launcher
                    check.setattr(linux_launcher, "time", SimpleNamespace(sleep=should_not_wait))
                    with hold_control_container_slot_v1(paths, maintenance):
                        assert (context / "maintenance-slot").is_dir()
                guard = os.open(context, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    with pytest.raises(BlockingIOError):
                        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(guard)
            waiting = Event()

            def both_addresses_busy(duration: float) -> None:
                waiting.set()
                time.sleep(duration)

            monkeypatch.setattr(launcher, "time", SimpleNamespace(sleep=both_addresses_busy))

            def next_import() -> ImportProcessingSlotV1 | None:
                with hold_control_container_slot_v1(paths, plan("process-import-package")) as assigned:
                    return assigned

            with (ThreadPoolExecutor(max_workers=1) as executor,
                  hold_control_container_slot_v1(paths, plan("process-import-package"))):
                with hold_control_container_slot_v1(paths, plan("process-import-package")):
                    waiter = executor.submit(next_import)
                    assert waiting.wait(2)
                assert waiter.result(timeout=3) is ImportProcessingSlotV1.SECOND
            deletion = build_local_command_plan_v1(("internal", "run-due", "--task-set", "deletion",
                                                     "--reconcile-result-unknown"))
            with (hold_control_container_slot_v1(paths, deletion) as coordinator,
                  hold_control_container_slot_v1(paths, plan("process-import-package")) as importer):
                assert coordinator is ImportProcessingSlotV1.FIRST and importer is ImportProcessingSlotV1.SECOND
                guard = os.open(context / "outbox-slot", os.O_RDONLY | os.O_DIRECTORY)
                try:
                    with pytest.raises(BlockingIOError):
                        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(guard)
            # 固定地址已被预留但没有命令执行。排队者不能挡住独占备份。
            with ThreadPoolExecutor(max_workers=1) as executor:
                guards = [os.open(context / f"import-slot-{slot.value}", os.O_RDONLY | os.O_DIRECTORY)
                          for slot in ImportProcessingSlotV1]
                parent = os.open(context, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    for guard in guards:
                        fcntl.flock(guard, fcntl.LOCK_EX)
                    waiting.clear()
                    pending = executor.submit(next_import)
                    assert waiting.wait(2)
                    fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    for guard in guards:
                        fcntl.flock(guard, fcntl.LOCK_UN)
                    assert not pending.done()
                finally:
                    for guard in guards:
                        os.close(guard)
                    os.close(parent)
                assert pending.result(timeout=3) is ImportProcessingSlotV1.FIRST
            with hold_control_container_slot_v1(paths, plan("process-import-package")) as available:
                assert available is ImportProcessingSlotV1.FIRST
                expiry = build_local_command_plan_v1(("internal", "access-change-publish-due"))
                def scan() -> None:
                    with hold_control_container_slot_v1(paths, expiry):
                        pass

                with ThreadPoolExecutor(max_workers=1) as executor:
                    with hold_control_container_slot_v1(paths, plan("process-import-package")):
                        waiting.clear()
                        scan_result = executor.submit(scan)
                        assert waiting.wait(2)
                        # 扫描仍等地址，维护锁必须可领取。执行中的扫描在下面独立核验。
                        guard = os.open(context / "outbox-slot", os.O_RDONLY | os.O_DIRECTORY)
                        try:
                            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        finally:
                            os.close(guard)
                    scan_result.result(timeout=3)
                claimed = []
                real_flock = fcntl.flock

                def observed_flock(descriptor: int, flags: int) -> None:
                    real_flock(descriptor, flags)
                    claimed.append(Path(os.readlink(f"/proc/self/fd/{descriptor}")).name)

                monkeypatch.setattr(fcntl, "flock", observed_flock)
                with (hold_control_container_slot_v1(paths, expiry) as scanner,
                      hold_control_container_slot_v1(paths, plan("process-knowledge-version-build")) as build):
                    assert scanner is ImportProcessingSlotV1.SECOND and build is None
                    assert claimed.index("outbox-slot") < claimed.index(f"import-slot-{scanner.value}")
                    guard = os.open(context / "outbox-slot", os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        with pytest.raises(BlockingIOError):
                            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    finally:
                        os.close(guard)


@pytest.mark.parametrize("failure_point", ["entry", "exit", "leaf", "leaf-and-exit"])
def test_parent_guard_missing_is_distinct_from_exact_leaf_absence(tmp_path: Path, failure_point: str) -> None:
    """父绑定失效不能成为叶已缺失；有效父目录内的精确 ENOENT 保持原异常。"""
    leaf_error = FileNotFoundError("exact leaf absent")
    guard_error = FileNotFoundError("approved parent absent")
    calls = 0

    class ParentBinding:
        run_root = tmp_path
        run_directory = SimpleNamespace(descriptor=37)

        def require_unchanged(self) -> None:
            nonlocal calls
            calls += 1
            if ((failure_point == "entry" and calls == 1)
                    or (failure_point in {"exit", "leaf-and-exit"} and calls == 2)):
                raise guard_error

        def host_path(self, path: Path) -> Path:
            return path

    with (pytest.raises(OSError) as failure,
          # 故障注入替身：父目录绑定只提供本用例需要的核验行为，触发真实宿主拒绝。
          DeploymentPathsV1.open_host_parent(cast(DeploymentPathsV1, ParentBinding()), tmp_path / "leaf")):
        if failure_point in {"leaf", "leaf-and-exit"}:
            raise leaf_error
    if failure_point == "leaf":
        assert failure.value is leaf_error
    else:
        assert not isinstance(failure.value, FileNotFoundError)
        assert failure.value.__cause__ is guard_error


@pytest.mark.parametrize(
    ("source", "relative"),
    (
        (str(KNOWLEDGE_CANDIDATE_LOCK_PATH), "artifacts/" + "a" * 40 + "/config/lyraflock-kb/candidate-lock.json"),
        (
            str(KNOWLEDGE_TASK_BROKER_ROOT_PATH / "op"),
            str(KNOWLEDGE_RUNTIME_ISOLATED_RELATIVE_ROOT / "task-broker" / "op"),
        ),
        (str(KNOWLEDGE_STATE_ROOT_PATH / "oci"), "state/lyraflock-kb/oci"),
        (str(KNOWLEDGE_CANONICAL_ROOT_PATH / "space"), "data/lyraflock-kb/canonical/space"),
        (str(KNOWLEDGE_RESTORE_ROOT_PATH / "canonical"), "restore/lyraflock-kb/canonical"),
        (str(KNOWLEDGE_MODEL_ROOT_PATH / "model" / "revision"), "data/lyraflock-kb/models/model/revision"),
    ),
)
def test_mapping_changes_only_host_prefix_and_keeps_production(
    isolated_paths: DeploymentPathsV1,
    source: str,
    relative: str,
) -> None:
    """宿主路径只按精确前缀映射，生产路径保持原值。"""
    assert PRODUCTION_DEPLOYMENT_PATHS_V1.host_path(Path(source)) == Path(source)
    assert isolated_paths.host_path(Path(source)) == Path("/tmp/approved/runs") / _RUN_REF / relative
    assert isolated_paths.host_path(Path("/srv/lyraflock-kb-other/file")) == Path("/srv/lyraflock-kb-other/file")
    assert isolated_paths.host_path(Path("/data/lyraflock-kb/other/file")) == Path("/data/lyraflock-kb/other/file")
    assert isolated_paths.host_path(Path("/data/lyraflock-kb/models-other/file")) == Path(
        "/data/lyraflock-kb/models-other/file"
    )
    assert isolated_paths.host_path(Path(KNOWLEDGE_KBCTL_LAUNCH_PATH)) == (
        Path("/opt/lyraflock-kb/instances/workbench") / ("a" * 40) / "libexec/kbctl-launch"
    )


def test_runtime_path_contract_values() -> None:
    """固定运行制品对外约定的宿主路径，不绑定消费者的源码写法。"""

    expected = {
        KNOWLEDGE_CANDIDATE_LOCK_PATH: "/etc/lyraflock-kb/candidate-lock.json",
        KNOWLEDGE_BINDING_PROBE_PATH: "/usr/local/libexec/lyraflock-kb/kb-binding-probe",
        KNOWLEDGE_KBCTL_LAUNCH_PATH: "/usr/local/libexec/lyraflock-kb/kbctl-launch",
        KNOWLEDGE_ACCESS_CHANGE_RECORD_ROOT_PATH: "/run/lyraflock-kb/access-change",
        KNOWLEDGE_APPLICATION_BINDING_PATH: "/etc/lyraflock-kb/application-binding.json",
        KNOWLEDGE_APPLICATION_HOST_OBSERVATION_PATH: "/run/lyraflock-kb/application-host-observation.json",
        KNOWLEDGE_APPLICATION_PRODUCER_RESULT_PATH: "/run/lyraflock-kb/application-producer-result.json",
        KNOWLEDGE_APPLICATION_READER_PATH: "/etc/lyraflock-kb/application-reader.json",
        KNOWLEDGE_AUTHORITATIVE_OBSERVATION_REQUEST_PATH: "/run/lyraflock-kb/authoritative-observation-request.json",
        KNOWLEDGE_BINDING_RECORD_ROOT_PATH: "/var/lib/lyraflock-kb/binding-validation-records",
        KNOWLEDGE_BUILD_STAGING_ROOT_PATH: "/srv/lyraflock-kb/build",
        KNOWLEDGE_BUILD_FINALIZATION_TOKENIZER_BINDING_PATH: "/run/lyraflock-kb/build-finalization-tokenizer.json",
        KNOWLEDGE_DOCLING_RUNTIME_VERIFICATION_RECORD_PATH: (
            "/var/lib/lyraflock-kb/image-build-verification-records/docling-worker-runtime-check.json"
        ),
        KNOWLEDGE_DOCUMENT_PARSER_SOCKET_ROOT_PATH: "/run/lyraflock-kb/document-parser",
        KNOWLEDGE_DOCUMENT_PROCESSING_RUNTIME_BINDING_PATH: (
            "/run/lyraflock-kb/document-processing-runtime-binding.json"
        ),
        KNOWLEDGE_EVALUATION_POLICY_PATH: "/etc/lyraflock-kb/evaluation-policy.json",
        KNOWLEDGE_IMPORT_BUILD_TASK_INPUT_PATH: "/run/lyraflock-kb/import-build-task.json",
        KNOWLEDGE_INBOX_ROOT_PATH: "/srv/lyraflock-kb/inbox",
        KNOWLEDGE_ONE_SHOT_INPUT_PATH: "/run/lyraflock-kb/input.json",
        KNOWLEDGE_PRODUCED_SECRET_ROOT_PATH: "/run/lyraflock-kb/produced-secrets",
        KNOWLEDGE_PRODUCER_CONTEXT_PATH: "/run/lyraflock-kb/producer-context.json",
        KNOWLEDGE_REQUEST_TARGET_PATH: "/run/lyraflock-kb/request.json",
        KNOWLEDGE_SECRET_TMPFS_ROOT_PATH: "/run/lyraflock-kb/secrets",
        KNOWLEDGE_SFTP_BINDING_PATH: "/etc/lyraflock-kb/sftp-binding.json",
        KNOWLEDGE_STORAGE_CAPACITY_PATH: "/etc/lyraflock-kb/storage-capacity.json",
        KNOWLEDGE_TASK_RESULT_ROOT_PATH: "/run/lyraflock-kb/task-result",
        KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH: "/etc/lyraflock-kb/SHA256SUMS.txt",
    }
    assert {str(path): literal for path, literal in expected.items()} == {
        literal: literal for literal in expected.values()
    }


def test_host_executable_contract_values() -> None:
    """固定受控宿主命令的绝对路径，避免部署环境选择发生隐式变化。"""

    expected = {
        HOST_BUSCTL_EXECUTABLE_PATH: "/usr/bin/busctl",
        HOST_DOCKER_EXECUTABLE_PATH: "/usr/bin/docker",
        HOST_FINDMNT_EXECUTABLE_PATH: "/usr/bin/findmnt",
        HOST_GROUPADD_EXECUTABLE_PATH: "/usr/sbin/groupadd",
        HOST_JOURNALCTL_EXECUTABLE_PATH: "/usr/bin/journalctl",
        HOST_MOUNT_EXECUTABLE_PATH: "/usr/bin/mount",
        HOST_MOUNTPOINT_EXECUTABLE_PATH: "/usr/bin/mountpoint",
        HOST_NOLOGIN_SHELL_PATH: "/usr/sbin/nologin",
        HOST_NVIDIA_CTK_EXECUTABLE_PATH: "/usr/bin/nvidia-ctk",
        HOST_PYTHON312_EXECUTABLE_PATH: "/opt/lyraflock-kb/python/bin/python3.12",
        HOST_RUNUSER_EXECUTABLE_PATH: "/usr/sbin/runuser",
        HOST_SUDO_EXECUTABLE_PATH: "/usr/bin/sudo",
        HOST_SYSTEMCTL_EXECUTABLE_PATH: "/usr/bin/systemctl",
        HOST_SYSTEMD_ANALYZE_EXECUTABLE_PATH: "/usr/bin/systemd-analyze",
        HOST_SYSTEMD_ESCAPE_EXECUTABLE_PATH: "/usr/bin/systemd-escape",
        HOST_SYSTEMD_TMPFILES_EXECUTABLE_PATH: "/usr/bin/systemd-tmpfiles",
        HOST_UMOUNT_EXECUTABLE_PATH: "/usr/bin/umount",
        HOST_USERADD_EXECUTABLE_PATH: "/usr/sbin/useradd",
        HOST_USERMOD_EXECUTABLE_PATH: "/usr/sbin/usermod",
        HOST_VISUDO_EXECUTABLE_PATH: "/usr/sbin/visudo",
    }
    assert {str(path): literal for path, literal in expected.items()} == {
        literal: literal for literal in expected.values()
    }


def test_runtime_identity_contract_values() -> None:
    """已部署文件与服务依赖固定身份及共享组关系，调整源码组织不改变这些值。"""
    assert RUNTIME_UID == RUNTIME_GID == 10001
    assert IMPORT_BUILD_WORKER_UID_V1 == IMPORT_BUILD_WORKER_GID_V1 == 10020
    assert DOCUMENT_PARSER_UID_V1 == DOCUMENT_PARSER_GID_V1 == 10021
    assert CLAMAV_SCANNER_UID_V1 == CLAMAV_SCANNER_GID_V1 == 10022
    assert QDRANT_SNAPSHOT_TASK_UID_V1 == QDRANT_SNAPSHOT_TASK_GID_V1 == 10023
    assert ACCESS_CHANGE_PUBLISH_TASK_UID_V1 == ACCESS_CHANGE_PUBLISH_TASK_GID_V1 == 10027
    assert EVALUATION_EXECUTION_UID_V1 == 10030
    assert EVALUATION_EXECUTION_GID_V1 == KNOWLEDGE_SERVICE_GID_V1


def test_host_control_layout_contract_values() -> None:
    """容器状态入口、受控 PATH 与评测控制端点保持既有部署约定。"""
    assert (CONTAINER_APPLICATION_ROOT / LOCAL_STATE_PATH).as_posix() == "/app/.local_state"
    assert HOST_CONTROL_SECURE_PATH_V1 == "/usr/sbin:/usr/bin:/sbin:/bin"
    assert EVALUATION_CONTROL_DIRECTORY_V1.as_posix() == "/run/lyraflock-kb/evaluation-control"


def test_bound_input_cannot_be_reused_for_another_run_or_production(isolated_paths: DeploymentPathsV1) -> None:
    """相同冻结输入在不同根和生产环境形成不同身份。"""
    digest = "sha256:" + "a" * 64
    assert PRODUCTION_DEPLOYMENT_PATHS_V1.bind_input_digest(digest) == digest
    bound = isolated_paths.bind_input_digest(digest)
    with pytest.raises(ValueError, match="运行目录句柄"):
        replace(isolated_paths, run_ref="0193d344-9a10-7000-8000-000000000002")
    assert isolated_paths.run_directory is not None
    other_directory = replace(
        isolated_paths.run_directory,
        bindings=(
            *isolated_paths.run_directory.bindings[:-1],
            replace(
                isolated_paths.run_directory.bindings[-1],
                name="0193d344-9a10-7000-8000-000000000002",
                snapshot=os.stat_result((0, 5, 1, 1, 0, 0, 0, 0, 0, 0)),
            ),
        ),
    )
    other = replace(isolated_paths, run_ref="0193d344-9a10-7000-8000-000000000002", run_directory=other_directory)
    assert bound != digest
    assert bound != other.bind_input_digest(digest)


def test_isolated_path_checks_live_root_before_mapping(
    isolated_paths: DeploymentPathsV1, monkeypatch: pytest.MonkeyPatch
) -> None:
    """根身份变化时拒绝映射，不复用旧能力检查。"""
    def changed(_root: object) -> None:
        raise OSError("root replaced")

    monkeypatch.setattr(paths_module, "verify_approved_isolated_root_v1", changed)
    with pytest.raises(OSError, match="root replaced"):
        isolated_paths.host_path(Path("/run/lyraflock-kb/secrets"))


def test_same_deployment_selects_launcher_engine_and_parent_endpoint_binding(
    isolated_paths: DeploymentPathsV1, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实组合构造的 launcher 与 engine 共用隔离端点，父绑定保留其同网 PG/Q/TEI。"""
    from knowledge_base import composition
    from knowledge_base.adapters.execution import linux_launcher_proofs, storage_capacity
    from knowledge_base.adapters.execution.knowledge_service_endpoints_runtime import (
        knowledge_service_endpoints_binding_bytes_v1,
    )
    from knowledge_base.adapters.execution.linux_launcher import PosixInvocationScopedTaskBrokerFactoryV1
    from knowledge_base.adapters.execution.linux_task_engine import PosixDockerOneShotHostTaskEngineV1
    from knowledge_base.domain.execution.local_launcher import OneShotDirectTaskTypeV1
    from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointProfileV1
    from knowledge_base.domain.execution.storage_capacity import StorageCapacityProfileV1
    from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
    from tests.unit.host_runtime.knowledge_base.execution._linux_task_engine_profile_resolution_test_support import (
        _DIGEST_A,
        _IMAGE_REFERENCE,
        _INVOCATION_REF,
        _TOKENIZER_BINDING,
        _VERSION_BASELINE,
    )
    from tests.unit.knowledge_base.execution._knowledge_service_endpoints_test_support import _task_input

    monkeypatch.setattr(
        linux_launcher_proofs.CandidateLockedLauncherProofsV1, "resolve_tokenizer_binding_v1",
        lambda _self, _baseline: _TOKENIZER_BINDING,
    )
    monkeypatch.setattr(
        storage_capacity, "read_installed_capacity_profile_v1",
        lambda paths: StorageCapacityProfileV1.DEVELOPMENT_WORKBENCH
        if paths is isolated_paths else pytest.fail("容量策略必须从同一部署读取"),
    )
    launcher = composition.build_linux_local_launcher_v1(deployment_paths=isolated_paths)
    endpoints = launcher._service_endpoints  # noqa: SLF001
    assert endpoints.profile is KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION
    assert endpoints.control_container_network_address == ("knowledge_data", "172.28.241.80")
    assert isinstance(launcher._broker_factory, PosixInvocationScopedTaskBrokerFactoryV1)
    engine = launcher._broker_factory._engine_factory(  # noqa: SLF001
        _INVOCATION_REF, _VERSION_BASELINE, _IMAGE_REFERENCE, _DIGEST_A, None,
    )
    assert isinstance(engine, PosixDockerOneShotHostTaskEngineV1)
    assert engine._service_endpoints is endpoints  # noqa: SLF001
    assert engine._storage_capacity_profile is StorageCapacityProfileV1.DEVELOPMENT_WORKBENCH  # noqa: SLF001
    import json

    from knowledge_base.domain.build.build_reuse import file_index_inputs_digest

    candidate_path = REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json"
    candidate = json.loads(candidate_path.read_bytes())
    registry = linux_launcher_proofs.CandidateLockedOneShotProducerRegistryV1(deployment_paths=isolated_paths)
    monkeypatch.setattr(type(registry._candidate_cache), "load", lambda _self, _baseline: candidate)  # noqa: SLF001
    direct = engine._profile_resolver.resolve(  # noqa: SLF001
        registry.resolve(OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER, baseline=replace(
            _VERSION_BASELINE, vector_profile_digest=file_index_inputs_digest(candidate),
        )),
    )
    qdrant = engine._profile_resolver.resolve(  # noqa: SLF001
        registry.resolve(OutboxTaskTypeV1.QDRANT_CONTROL, baseline=_VERSION_BASELINE),
    )
    postgres = engine._profile_resolver.resolve(  # noqa: SLF001
        registry.resolve(OutboxTaskTypeV1.DELETION, baseline=_VERSION_BASELINE), deletion_leaf="postgres",
    )
    assert direct.network_addresses == (("knowledge_data", "172.28.241.40"),)
    assert direct.network_addresses_by_task == (("knowledge_version_build", ("knowledge_embedding", "172.28.242.40")),)
    assert qdrant.network_addresses == (("knowledge_data", "172.28.241.81"),)
    assert postgres.network_addresses == (("knowledge_data", "172.28.241.82"),)
    raw = knowledge_service_endpoints_binding_bytes_v1(
        endpoints, task_input=_task_input(), worker_profile_digest=_DIGEST_A,
    )
    assert b"172.28.241.50" in raw and b"172.28.241.30" in raw and b"172.28.242.30" in raw
    assert b"172.30." not in raw
    assert PRODUCTION_DEPLOYMENT_PATHS_V1.service_endpoints.profile is KnowledgeServiceEndpointProfileV1.PRODUCTION


def test_engine_rejects_network_profile_from_another_deployment(isolated_paths: DeploymentPathsV1) -> None:
    """不能把正式网络对象注入批准隔离路径能力。"""
    from knowledge_base.adapters.execution.linux_task_engine import PosixDockerOneShotHostTaskEngineV1
    from tests.unit.host_runtime.knowledge_base.execution._linux_task_engine_profile_resolution_test_support import (
        _DIGEST_A,
        _IMAGE_REFERENCE,
        _INVOCATION_REF,
        _VERSION_BASELINE,
    )

    with pytest.raises(ValueError, match="endpoints deployment mismatch"):
        PosixDockerOneShotHostTaskEngineV1(
            launcher_invocation_ref=_INVOCATION_REF, version_baseline=_VERSION_BASELINE,
            project_image_reference=_IMAGE_REFERENCE, project_image_manifest_digest=_DIGEST_A,
            deployment_paths=isolated_paths, service_endpoints=PRODUCTION_DEPLOYMENT_PATHS_V1.service_endpoints,
        )


@pytest.mark.skipif(os.name != "posix" or getattr(os, "geteuid", lambda: -1)() != 0, reason="需要 POSIX root")
@pytest.mark.parametrize("failure_point", ["entry", "exit", "leaf-and-exit"])
@pytest.mark.requires_root
def test_real_parent_binding_loss_cannot_be_interpreted_as_leaf_absence(failure_point: str) -> None:
    """真实中间父层改名时，进入失败和异常退出复核均保留完整性失败。"""
    with tempfile.TemporaryDirectory(prefix="lyraflock-kb-parent-", dir="/tmp") as temporary:
        root = Path(temporary)
        run = root / "runs" / _RUN_REF
        parent = run / "parent"
        parent.mkdir(parents=True, mode=0o700)
        detached = run / "detached-parent"
        with bind_isolated_deployment_paths_v1(
            approved_test_root=root, run_ref=_RUN_REF,
            instance_resources=WORKBENCH_RESOURCES,
        ) as paths:
            try:
                if failure_point == "entry":
                    parent.rename(detached)
                with (pytest.raises(OSError) as failure,
                      paths.open_host_parent(parent / "absent") as (descriptor, leaf)):
                    parent.rename(detached)
                    if failure_point == "leaf-and-exit":
                        os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=descriptor)
                assert not isinstance(failure.value, FileNotFoundError)
                assert isinstance(failure.value.__cause__, FileNotFoundError)
            finally:
                detached.rename(parent)


@pytest.mark.skipif(os.name != "posix" or getattr(os, "geteuid", lambda: -1)() != 0, reason="需要 POSIX root")
@pytest.mark.parametrize("parent", ("/tmp", "/var/lib"))
@pytest.mark.requires_root
def test_binding_keeps_real_run_directory_and_rejects_replacement(parent: str) -> None:
    """临时与持久安装根都验证真实父链；运行目录被替换时不能复用原能力。"""

    with tempfile.TemporaryDirectory(prefix="lyraflock-kb-deployment-", dir=parent) as temporary:
        root = Path(temporary)
        run = root / "runs" / _RUN_REF
        run.mkdir(parents=True)
        detached = run.with_name(run.name + "-old")
        try:
            with (
                pytest.raises(OSError),
                bind_isolated_deployment_paths_v1(
                    approved_test_root=root, run_ref=_RUN_REF,
                    instance_resources=WORKBENCH_RESOURCES,
                ) as paths,
            ):
                run.rename(detached)
                run.mkdir()
                paths.host_path(Path("/srv/lyraflock-kb/canonical"))
        finally:
            if detached.exists():
                run.rmdir()
                detached.rename(run)


@pytest.mark.skipif(os.name != "posix" or getattr(os, "geteuid", lambda: -1)() != 0, reason="需要 POSIX root")
@pytest.mark.parametrize(
    "case", ("mapped", "global", "link", "parent_link", "writable_parent", "foreign_parent", "fifo"),
)
@pytest.mark.requires_root
def test_mount_preflight_distinguishes_run_paths_from_fixed_system_assets(case: str) -> None:
    """实例使用原稳定根；系统只读来源可预检，但链接、可写或外部所有者父链仍拒绝。"""
    from knowledge_base.adapters.execution.task_runtime_files import _verify_root_anchored_mount_source_v1

    with (tempfile.TemporaryDirectory(prefix="lyraflock-kb-mount-run-", dir="/var/lib") as isolated,
          tempfile.TemporaryDirectory(prefix="lyraflock-kb-mount-asset-", dir="/var/lib") as global_asset):
        root, asset_root = Path(isolated), Path(global_asset)
        run = root / "runs" / _RUN_REF
        run.mkdir(parents=True, mode=0o700)
        target = asset_root / "asset"
        target.write_bytes(b"synthetic-runtime-asset")
        target.chmod(0o444)
        with bind_isolated_deployment_paths_v1(
            approved_test_root=root, run_ref=_RUN_REF,
            instance_resources=WORKBENCH_RESOURCES,
        ) as paths:
            if case == "mapped":
                target = paths.host_path(Path("/etc/lyraflock-kb/static-input"))
                target.parent.mkdir(parents=True, mode=0o700)
                target.write_bytes(b"synthetic-instance-input")
                target = Path("/etc/lyraflock-kb/static-input")
            elif case == "link":
                link = asset_root / "link"
                link.symlink_to(target)
                target = link
            elif case == "parent_link":
                link = asset_root / "parent"
                link.symlink_to(asset_root, target_is_directory=True)
                target = link / "asset"
            elif case == "writable_parent":
                asset_root.chmod(0o777)
            elif case == "foreign_parent":
                os.chown(asset_root, 10042, 10042)
            elif case == "fifo":
                target.unlink()
                os.mkfifo(target, 0o400)
            try:
                if case in {"mapped", "global"}:
                    _verify_root_anchored_mount_source_v1(target, deployment_paths=paths)
                else:
                    with pytest.raises(OSError):
                        _verify_root_anchored_mount_source_v1(target, deployment_paths=paths)
                with pytest.raises(ValueError), paths.open_host_parent(asset_root / "asset"):
                    raise AssertionError("system asset acquired an isolated write capability")
            finally:
                os.chown(asset_root, 0, 0)
                asset_root.chmod(0o700)


def test_frozen_install_entrypoints_bind_only_the_approved_run() -> None:
    """两个真实制品的 main 只接受构建时固定值，生产 main 字节保持原值。"""

    from deploy.knowledge_base import binding_probe_artifact, kbctl_launch_artifact

    for source in (kbctl_launch_artifact._MAIN_SOURCE, binding_probe_artifact._MAIN_SOURCE):  # noqa: SLF001
        frozen = kbctl_launch_artifact._frozen_deployment_main_v1(  # noqa: SLF001
            source,
            approved_test_root=PurePosixPath("/tmp/lyraflock-kb-followup"),
            run_ref=_RUN_REF,
        )
        compile(frozen, "__main__.py", "exec")
        assert b"approved_test_root='/tmp/lyraflock-kb-followup'" in frozen
        assert _RUN_REF.encode("ascii") in frozen
        persistent = kbctl_launch_artifact._frozen_deployment_main_v1(  # noqa: SLF001
            source, approved_test_root=PurePosixPath("/srv/lyraflock-kb-workbench"), run_ref=_RUN_REF,
        )
        compile(persistent, "__main__.py", "exec")
        assert b"approved_test_root='/srv/lyraflock-kb-workbench'" in persistent
        assert (
            kbctl_launch_artifact._frozen_deployment_main_v1(  # noqa: SLF001
                source,
                approved_test_root=None,
                run_ref=None,
            )
            == source
        )
        with pytest.raises(ValueError):
            kbctl_launch_artifact._frozen_deployment_main_v1(  # noqa: SLF001
                source,
                approved_test_root=PurePosixPath("/tmp/root/arbitrary"),
                run_ref=_RUN_REF,
            )


@pytest.mark.skipif(os.name != "posix" or getattr(os, "geteuid", lambda: -1)() != 0, reason="需要 POSIX root")
@pytest.mark.requires_root
def test_explicit_empty_credential_keeps_file_and_directory_identity_checks() -> None:
    """空模型凭据可显式读取；默认非空、权限和无链接规则不因空值声明改变。"""
    from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1

    with tempfile.TemporaryDirectory(prefix="lyraflock-kb-empty-secret-", dir="/tmp") as temporary:
        root = Path(temporary)
        run = root / "runs" / _RUN_REF
        run.mkdir(parents=True, mode=0o700)
        with bind_isolated_deployment_paths_v1(
            approved_test_root=root, run_ref=_RUN_REF,
            instance_resources=WORKBENCH_RESOURCES,
        ) as paths:
            secret = run / "credential"
            secret.write_bytes(b"")
            secret.chmod(0o400)
            with pytest.raises(OSError):
                read_trusted_root_regular_v1(secret, mode=0o400, maximum_bytes=8192, approved_root=paths.approved_root)
            assert read_trusted_root_regular_v1(secret, mode=0o400, maximum_bytes=8192,
                approved_root=paths.approved_root, allow_empty=True) == b""
            secret.chmod(0o444)
            with pytest.raises(OSError):
                read_trusted_root_regular_v1(secret, mode=0o400, maximum_bytes=8192,
                    approved_root=paths.approved_root, allow_empty=True)


@pytest.mark.skipif(os.name != "posix" or getattr(os, "geteuid", lambda: -1)() != 0, reason="需要 POSIX root")
@pytest.mark.parametrize("operation", ("engine_write", "launcher_write", "owner_publish", "mkdir"))
@pytest.mark.requires_root
def test_created_inode_is_rolled_back_if_run_changes_at_final_verification(
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    """最终根复核失败也必须用保留父 FD 撤销旧树 inode，不能触碰新同名树。"""

    from knowledge_base.adapters.execution import linux_launcher

    original = DeploymentPathsV1.open_host_parent
    with tempfile.TemporaryDirectory(prefix="lyraflock-kb-deployment-", dir="/tmp") as temporary:
        root = Path(temporary)
        run = root / "runs" / _RUN_REF
        directory = run / "runtime" / "lyraflock-kb" / "task-state"
        directory.mkdir(parents=True)
        for part in (run.parent, run, run / "runtime", run / "runtime" / "lyraflock-kb", directory):
            part.chmod(0o700)
        detached = run.with_name(run.name + "-old")
        changed = False

        @contextmanager
        def change_before_final_check(
            self: DeploymentPathsV1, path: Path, *, parent_owner_pairs: frozenset[tuple[int, int]] | None = None
        ) -> Iterator[tuple[int, str]]:
            nonlocal changed
            with original(self, path, parent_owner_pairs=parent_owner_pairs) as bound:
                yield bound
                if not changed:
                    changed = True
                    run.rename(detached)
                    run.mkdir(mode=0o700)

        with bind_isolated_deployment_paths_v1(
            approved_test_root=root, run_ref=_RUN_REF,
            instance_resources=WORKBENCH_RESOURCES,
        ) as paths:
            monkeypatch.setattr(DeploymentPathsV1, "open_host_parent", change_before_final_check)
            target = directory / "created"
            try:
                with pytest.raises(OSError):
                    if operation == "engine_write":
                        _task_files._write_create_new_v1(target, b"x", 0o400, deployment_paths=paths)  # noqa: SLF001
                    elif operation == "launcher_write":
                        linux_launcher._write_create_new(  # noqa: SLF001
                            target,
                            b"x",
                            owner_uid=0,
                            owner_gid=0,
                            mode=0o400,
                            deployment_paths=paths,
                        )
                    elif operation == "owner_publish":
                        _task_files._publish_create_new_v1(target, b"x", 0o400, deployment_paths=paths)  # noqa: SLF001
                    else:
                        _task_files._mkdir_exact_v1(target, 0o700, deployment_paths=paths)  # noqa: SLF001
                assert changed
                assert not (detached / target.relative_to(run)).exists()
                assert not tuple(run.iterdir())
            finally:
                if detached.exists():
                    run.rmdir()
                    detached.rename(run)


@pytest.mark.skipif(os.name != "posix" or getattr(os, "geteuid", lambda: -1)() != 0, reason="需要 POSIX root")
@pytest.mark.requires_root
def test_service_owned_leaf_parent_requires_exact_profile_identity() -> None:
    """服务目录不成为新批准根；仅最终父层可按既有 profile 指定 UID/GID 打开。"""

    with tempfile.TemporaryDirectory(prefix="lyraflock-kb-deployment-", dir="/tmp") as temporary:
        root = Path(temporary)
        run = root / "runs" / _RUN_REF
        directory = run / "runtime" / "lyraflock-kb" / "produced-secret"
        directory.mkdir(parents=True)
        directory.chmod(0o700)
        os.chown(directory, 10033, 10033)
        try:
            with bind_isolated_deployment_paths_v1(
                approved_test_root=root, run_ref=_RUN_REF,
                instance_resources=WORKBENCH_RESOURCES,
            ) as paths:
                with pytest.raises(OSError), paths.open_host_parent(directory / "token"):
                    pass
                with paths.open_host_parent(directory / "token", parent_owner_pairs=frozenset({(10033, 10033)})) as (
                    parent,
                    leaf,
                ):
                    fd = os.open(leaf, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400, dir_fd=parent)
                    os.close(fd)
                    os.unlink(leaf, dir_fd=parent)
                with (
                    pytest.raises(OSError),
                    paths.open_host_parent(
                        directory / "token",
                        parent_owner_pairs=frozenset({(IMPORT_BUILD_WORKER_UID_V1, IMPORT_BUILD_WORKER_GID_V1)}),
                    ),
                ):
                    pass
        finally:
            os.chown(directory, 0, 0)
