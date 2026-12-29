"""验证应用维护跨调用实际目录 flock、原未知 owner 和已登记对账身份的互斥。"""

from __future__ import annotations

import errno
import os
import subprocess
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from knowledge_base.adapters.execution import linux_task_engine as engine
from knowledge_base.adapters.execution import task_profiles as _profiles
from knowledge_base.adapters.execution import task_records as _records
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1, bind_isolated_deployment_paths_v1
from knowledge_base.adapters.execution.task_runtime_files import OwnedFileDescriptorV1
from knowledge_base.adapters.governance import application_transition
from knowledge_base.domain.execution.local_launcher import LocalLauncherFailure
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES
from tests.unit.host_runtime.knowledge_base.execution import _linux_launcher_security_test_support as security
from tests.unit.knowledge_base.governance import _governed_deletion_test_support as governed

pytestmark = pytest.mark.requires_root


@contextmanager
def _runtime() -> Iterator[tuple[engine.PosixDockerOneShotHostTaskEngineV1, DeploymentPathsV1, Path]]:
    """只创建真实批准根、run 与 broker 状态目录，持有部署路径能力直到锁释放。"""
    if os.name != "posix" or os.geteuid() != 0:
        pytest.skip("需要真实 Linux root 目录与 flock")
    with tempfile.TemporaryDirectory(prefix="lyraflock-application-lock-", dir="/run") as temporary:
        approved = Path(temporary)
        run_ref = "0193d344-9a10-7000-8000-000000000001"
        (approved / "runs" / run_ref).mkdir(parents=True, mode=0o700)
        with bind_isolated_deployment_paths_v1(
            approved_test_root=approved, run_ref=run_ref, instance_resources=WORKBENCH_RESOURCES,
        ) as paths:
            root = paths.host_path(Path("/run/lyraflock-kb/task-broker-state"))
            root.mkdir(parents=True, mode=0o700)
            for directory in (root, root.parent, root.parent.parent):
                directory.chmod(0o700)
            def forbidden_docker(
                arguments: Sequence[str], _timeout: int, _check: bool,
            ) -> subprocess.CompletedProcess[str]:
                """普通 startup 的原 direct 枚举端口明确为空；任何应用 Docker 动作都拒绝。"""
                if (tuple(arguments[:4]) == ("/usr/bin/docker", "ps", "--all", "--no-trunc")
                        and tuple(arguments[-4:]) == (
                            "--filter", "label=task_code=kb-import-build-worker", "--format", "{{.ID}}",
                        )):
                    return subprocess.CompletedProcess(arguments, 0, "", "")
                raise AssertionError("unexpected Docker call")

            host = engine.PosixDockerOneShotHostTaskEngineV1(
                launcher_invocation_ref=security._INVOCATION_REF,
                version_baseline=security._VERSION_BASELINE,
                project_image_reference="example.invalid/project@" + security._DIGEST_A,
                project_image_manifest_digest=security._DIGEST_A,
                deployment_paths=paths, command_runner=forbidden_docker,
            )
            try:
                yield host, paths, root
            finally:
                host._release_application_lock_v1()


def test_directory_flock_is_nonblocking_and_released_after_supervision() -> None:
    """不同 open-file-description 竞争立即失败；监督结束释放，不留下额外锁文件。"""
    with _runtime() as (host, paths, root):
        assert host._try_acquire_application_lock_v1()
        assert application_transition.open_application_maintenance_lock_v1(root, paths) is None
        host.supervise_after_client_exit()
        second = application_transition.open_application_maintenance_lock_v1(root, paths)
        assert second is not None
        second.close()
        assert list(root.iterdir()) == []


@pytest.mark.parametrize("failure_point", ["held-directory", "acquire-parent-exit"])
def test_directory_lock_does_not_follow_same_name_replacement(
    monkeypatch: pytest.MonkeyPatch, failure_point: str,
) -> None:
    """持有期拒绝同名目录替换；获取失败不遗留未交付的锁。"""
    with _runtime() as (host, paths, root):
        if failure_point == "held-directory":
            assert host._try_acquire_application_lock_v1()
            root.rename(root.with_name(root.name + "-old"))
            root.mkdir(mode=0o700)
            with pytest.raises(LocalLauncherFailure, match="lock_identity_invalid"):
                host._try_acquire_application_lock_v1()
            return
        import fcntl

        parent = root.parent
        detached = parent.with_name(parent.name + "-old")
        opened: list[int] = []
        require_lock = application_transition.require_application_maintenance_lock_v1

        def replace_parent_after_check(
            held: OwnedFileDescriptorV1, directory: Path, deployment_paths: DeploymentPathsV1,
        ) -> None:
            require_lock(held, directory, deployment_paths)
            assert held.value is not None
            opened.append(held.value)
            parent.rename(detached)
            parent.mkdir(mode=0o700)

        monkeypatch.setattr(
            application_transition, "require_application_maintenance_lock_v1", replace_parent_after_check,
        )
        try:
            with pytest.raises(OSError) as failure:
                application_transition.open_application_maintenance_lock_v1(root, paths)
            assert failure.value.__traceback__ is not None and len(opened) == 1
            with pytest.raises(OSError) as closed:
                os.fstat(opened[0])
            assert closed.value.errno == errno.EBADF
            competing = os.open(detached / root.name, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(competing)
        finally:
            if detached.exists():
                parent.rmdir()
                detached.rename(parent)


def test_unknown_application_owner_blocks_new_claim_but_allows_original_reconciliation() -> None:
    """内核锁已释放仍须核原完整 owner；只允许原 outbox 对账，不能靠另一空间领取绕过。"""
    with _runtime() as (host, _paths, root):
        task = governed._task(governed._binding())
        identity = _records.EngineTaskIdentityV1.from_task_input(task)
        profile = replace(security._engine_profile_v1(), task_type=OutboxTaskTypeV1.DELETION)
        resolved = _profiles.ResolvedProducerV1(
            image_reference="example.invalid/project@" + security._DIGEST_A,
            entrypoint=("/usr/local/libexec/lyraflock-kb/kb-one-shot-runner-v1", "kb-deletion-once"),
            uid=10001, gid=10001, cpu_limit="1", memory_limit="1GiB", pids_limit=64,
            maximum_runtime_seconds=300, network_addresses=(), read_only_mounts=(), read_write_mounts=(),
            secret_ids=(), request_mount=None, tmpfs_mounts=(), environment=(), deletion_leaf="application",
        )
        raw = _records.producer_recovery_record_bytes_v1(
            identity, profile, image_reference=resolved.image_reference,
            producer_uid=resolved.uid, producer_gid=resolved.gid,
            launcher_invocation_ref=security._INVOCATION_REF,
            action_code=None, secret_ids=(), produced_secret_ids=(), has_produced_secret_directory=False,
            has_request_file=False,
        )
        owner = root / (task.outbox_ref + ".json")
        owner.write_bytes(raw)
        owner.chmod(0o400)
        live_lock = application_transition.open_application_maintenance_lock_v1(root, _paths)
        assert live_lock is not None
        try:
            host.reconcile_startup()
            assert owner.read_bytes() == raw
        finally:
            live_lock.close()
        with pytest.raises(LocalLauncherFailure, match="previous_result_unknown"):
            host._require_application_task_lock_v1(allowed_outbox_ref=None)
        host._release_application_lock_v1()
        host._require_application_task_lock_v1(allowed_outbox_ref=task.outbox_ref)
        assert owner.read_bytes() == raw
        with pytest.raises(LocalLauncherFailure, match="previous_result_unknown"):
            host._require_application_task_lock_v1(allowed_outbox_ref=security._INVOCATION_REF)
        assert owner.read_bytes() == raw
