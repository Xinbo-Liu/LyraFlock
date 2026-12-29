"""原子恢复文件发布的完整可见性、父目录绑定和锁交接。"""

from __future__ import annotations

import errno
import os
import stat
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import cast

import pytest

from knowledge_base.adapters.execution import linux_task_engine as task_engine_adapter
from knowledge_base.adapters.execution import task_runtime_files as _task_files
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1, bind_isolated_deployment_paths_v1
from knowledge_base.adapters.execution.linux_task_engine import (
    PosixDockerOneShotHostTaskEngineV1,
    _DirectRecoveryRecordCleanupFailureV1,
)
from knowledge_base.domain.execution.local_launcher import LocalLauncherFailure
from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES
from tests.unit.host_runtime.knowledge_base.execution._linux_task_engine_profile_resolution_test_support import (
    _OPERATION_REF,
    _emulate_bound_parent_io,
    _regular_task_input_v1,
)


@pytest.mark.skipif(sys.platform != "linux", reason="需要 Linux 挂载标志和设备号")
@pytest.mark.parametrize(("hidden_options", "same_device", "visible_readonly", "valid"), [
    ("ro,nodev,noexec,nosuid", True, False, True),
    ("ro,nodev,noexec,nosuid", False, False, False),
    ("ro,nodev,noexec", True, False, False),
    ("rw,nodev,noexec,nosuid", True, True, False),
])
def test_secret_tmpfs_checks_visible_mount_and_all_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hidden_options: str,
    same_device: bool, visible_readonly: bool, valid: bool,
) -> None:
    """同一 tmpfs 可有只读投影，实际凭据根须可写，各层均须保持隔离。"""
    from types import SimpleNamespace

    device = tmp_path.stat().st_dev
    ident = f"{os.major(device)}:{os.minor(device)}"
    other = ident if same_device else f"{os.major(device)}:{os.minor(device) + 1}"
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        f"3 2 {other} / {tmp_path} {hidden_options} - tmpfs tmpfs rw\n"
        f"4 3 {ident} / {tmp_path} rw,nodev,noexec,nosuid - tmpfs tmpfs rw\n", encoding="ascii",
    )
    monkeypatch.setattr(_task_files, "_require_root_directory_v1", lambda *args, **kwargs: None)
    monkeypatch.setattr(os, "fstatvfs", lambda fd: SimpleNamespace(f_flag=os.ST_RDONLY if visible_readonly else 0))
    if valid:
        task_engine_adapter._require_root_tmpfs_mount_v1(tmp_path, mountinfo_file=mountinfo)
    else:
        with pytest.raises(OSError):
            task_engine_adapter._require_root_tmpfs_mount_v1(tmp_path, mountinfo_file=mountinfo)


@pytest.mark.skipif(os.name != "posix", reason="需要真实 POSIX FIFO")
def test_production_record_readers_reject_fifo_without_waiting(tmp_path: Path) -> None:
    """生产默认路径的三种记录读取都须即时拒绝 FIFO；子进程截止只保护测试自身。"""
    path = tmp_path / "record.json"
    os.mkfifo(path, 0o400)
    code = '''
import os
import sys
from pathlib import Path
from knowledge_base.adapters.execution import task_runtime_files as files

path = Path(sys.argv[1])
for read in (
    lambda: files._read_owned_file_v1(path, owner_uid=os.getuid(), owner_gid=os.getgid(), mode=0o400, maximum_bytes=32),
    lambda: files._read_root_file_v1(path, 0o400, 32),
    lambda: files._open_direct_recovery_record_v1(path),
):
    try:
        read()
    except OSError as error:
        assert str(error) in {"owned file identity", "file identity", "published file identity"}, str(error)
    else:
        raise AssertionError("FIFO accepted as a task record")
'''
    subprocess.run(
        [sys.executable, "-B", "-c", code, str(path)], check=True, capture_output=True, timeout=3,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    assert stat.S_ISFIFO(path.lstat().st_mode)


@pytest.mark.parametrize("fixed_root_missing", [False, True])
@pytest.mark.parametrize("cleanup_kind", ["direct", "observer"])
def test_runtime_directory_cleanup_can_resume_after_rmdir_sync_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fixed_root_missing: bool, cleanup_kind: str,
) -> None:
    """原目录叶已删可重新同步后完成；固定输入根缺失不能成为清理成功。"""
    root = tmp_path / "input"
    runtime = root / "operation"
    runtime.mkdir(parents=True)
    files = (runtime / "input.json",) if cleanup_kind == "direct" else ()
    for path in files:
        path.write_bytes(b"input")
    deployment = _emulate_bound_parent_io(tmp_path, monkeypatch)
    syncs = 0

    def fail_first_sync(_descriptor: int) -> None:
        nonlocal syncs
        syncs += 1
        if syncs == 1:
            raise OSError("interrupted rmdir sync")

    monkeypatch.setattr(os, "fsync", fail_first_sync)

    def cleanup() -> None:
        if cleanup_kind == "direct":
            PosixDockerOneShotHostTaskEngineV1._cleanup_direct_runtime_v1(  # noqa: SLF001
                runtime, files, remove_directory=True, deployment_paths=deployment,
            )
        else:
            task_engine_adapter._cleanup_exact_observer_directory_v1(  # noqa: SLF001
                runtime, owner_pairs=frozenset({(0, 0)}), members=(), deployment_paths=deployment,
            )

    failure_code = ("broker_runtime_cleanup_failed" if cleanup_kind == "direct"
                    else "task_authoritative_observation_cleanup_failed")
    with pytest.raises(LocalLauncherFailure, match=failure_code):
        cleanup()
    assert not runtime.exists() and syncs == 1
    if fixed_root_missing:
        root.rename(tmp_path / "detached-input")
        with pytest.raises(LocalLauncherFailure, match=failure_code):
            cleanup()
        assert syncs == 1
    else:
        cleanup()
        assert syncs == 2


@pytest.mark.parametrize("keep_result", [True, False])
@pytest.mark.parametrize("missing_root", [None, "input", "request", "result", "secret"])
def test_adopted_runtime_cleanup_replays_retired_directory_leaves_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keep_result: bool, missing_root: str | None,
) -> None:
    """部分清理接续接受已退休操作叶，固定根缺失仍失败；监督保留结果，未授权输出保持原状。"""
    roots = {name: tmp_path / name for name in ("input", "request", "result", "secret")}
    directories = {name: root / _OPERATION_REF for name, root in roots.items()}
    for directory in directories.values():
        directory.mkdir(parents=True)
    for directory, names in ((directories["input"], ("input.json", "producer-context.json")),
                             (directories["request"], ("request.json",)), (directories["result"], ("result.json",))):
        for name in names:
            (directory / name).write_bytes(b"original input")
    protected_output = roots["secret"] / "writer-output"
    protected_output.mkdir()
    (protected_output / "secret").write_bytes(b"protected output")
    deployment = _emulate_bound_parent_io(tmp_path, monkeypatch)
    monkeypatch.setattr(os, "fsync", lambda _descriptor: None)
    # 本用例只模拟 POSIX 父链；结果成员身份由既有真实结果目录用例核验。
    monkeypatch.setattr(task_engine_adapter, "_require_result_directory_v1", lambda *_args, **_kwargs: None)

    def cleanup() -> None:
        task_engine_adapter._remove_task_runtime_files_v1(  # noqa: SLF001
            directories["input"] / "input.json", directories["input"] / "producer-context.json",
            directories["input"], directories["request"] / "request.json", directories["result"],
            task_input=_regular_task_input_v1(), secret_directory=directories["secret"], secret_ids=(),
            secret_owner_uid=0, secret_owner_gid=0, produced_secret_directory=None, produced_secret_ids=(),
            keep_result=keep_result, deployment_paths=deployment,
        )

    cleanup()
    assert all(not directories[name].exists() for name in ("input", "request", "secret"))
    assert directories["result"].exists() is keep_result
    if missing_root is None:
        cleanup()
    else:
        roots[missing_root].rename(tmp_path / ("detached-" + missing_root))
        with pytest.raises((OSError, LocalLauncherFailure)):
            cleanup()
    output_root = (tmp_path / "detached-secret" if missing_root == "secret" else roots["secret"]) / "writer-output"
    assert (output_root / "secret").read_bytes() == b"protected output"


@pytest.mark.parametrize("remove_directory", [True, False])
@pytest.mark.parametrize("sync_failure", [True, False])
def test_direct_input_cleanup_requires_parent_sync_before_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remove_directory: bool, sync_failure: bool,
) -> None:
    """整目录删除同步原父一次；保留目录的回滚同步文件删除，失败不得报告输入清理完成。"""
    runtime = tmp_path / "operation"
    runtime.mkdir()
    paths = (runtime / "first", runtime / "second")
    for path in paths:
        path.write_bytes(b"input")
    events: list[str] = []

    class ParentBinding:
        approved_root = object()

        @contextmanager
        def open_host_parent(
            self, path: Path, *, parent_owner_pairs: frozenset[tuple[int, int]] | None = None,
        ) -> Iterator[tuple[int, str]]:
            yield (38 if path == runtime else 37), path.name

    unlink, rmdir, original_stat = os.unlink, os.rmdir, os.stat

    def stat_at(path: str | os.PathLike[str], **kwargs: object) -> os.stat_result:
        if kwargs.get("dir_fd") == 38:
            assert path == runtime.name
            return original_stat(runtime, follow_symlinks=False)
        # 故障注入替身：仅拦截待退休目录，其余 stat 参数仍交给系统实现。
        return original_stat(path, **kwargs)  # type: ignore[arg-type]

    def remove_leaf(leaf: str, *, dir_fd: int) -> None:
        assert dir_fd == 37
        unlink(runtime / leaf)
        events.append("unlink:" + leaf)

    def remove_directory_leaf(leaf: str, *, dir_fd: int) -> None:
        assert dir_fd == 38 and leaf == runtime.name
        rmdir(runtime)
        events.append("rmdir")

    def sync_parent(descriptor: int) -> None:
        events.append("sync:" + str(descriptor))
        if sync_failure:
            raise OSError("injected cleanup sync failure")

    monkeypatch.setattr(os, "unlink", remove_leaf)
    monkeypatch.setattr(os, "rmdir", remove_directory_leaf)
    monkeypatch.setattr(os, "stat", stat_at)
    monkeypatch.setattr(os, "fsync", sync_parent)

    def cleanup() -> None:
        PosixDockerOneShotHostTaskEngineV1._cleanup_direct_runtime_v1(  # noqa: SLF001
            runtime, paths, remove_directory=remove_directory,
            # 故障注入替身：以父绑定限定退休目录，观察部分删除失败后的原资源保留。
            deployment_paths=cast(DeploymentPathsV1, ParentBinding()),
        )

    if sync_failure:
        with pytest.raises(LocalLauncherFailure, match="broker_runtime_cleanup_failed"):
            cleanup()
    else:
        cleanup()
    assert not any(path.exists() for path in paths)
    assert runtime.exists() is (not remove_directory)
    assert events == (["unlink:second", "unlink:first", "rmdir", "sync:38"] if remove_directory else
                      ["unlink:second", "sync:37", "unlink:first", "sync:37"])


@pytest.mark.skipif(os.name != "posix", reason="需要 POSIX 目录描述符与同步操作")
@pytest.mark.parametrize("remove_directory", [True, False])
def test_direct_input_cleanup_syncs_the_actual_deletion_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remove_directory: bool,
) -> None:
    """真实 unlink/rmdir 的同步锚定删除所在 inode；整目录清理不逐叶重复同步。"""
    runtime = tmp_path / "operation"
    runtime.mkdir(mode=0o700)
    files = (runtime / "first", runtime / "second")
    for path in files:
        path.write_bytes(b"input")
    expected = os.stat(tmp_path if remove_directory else runtime)
    sync = os.fsync
    calls = 0

    def sync_actual_parent(descriptor: int) -> None:
        nonlocal calls
        assert os.path.samestat(expected, os.fstat(descriptor))
        calls += 1
        sync(descriptor)

    monkeypatch.setattr(os, "fsync", sync_actual_parent)
    PosixDockerOneShotHostTaskEngineV1._cleanup_direct_runtime_v1(  # noqa: SLF001
        runtime, files, remove_directory=remove_directory,
    )
    assert calls == (1 if remove_directory else len(files))
    assert not any(path.exists() for path in files)
    assert runtime.exists() is (not remove_directory)


@pytest.mark.skipif(os.name != "posix" or getattr(os, "geteuid", lambda: -1)() != 0, reason="需要 POSIX root")
@pytest.mark.parametrize("cleanup_kind", ["direct", "adopted", "observer"])
@pytest.mark.parametrize("fixed_root_missing", [False, True])
@pytest.mark.requires_root
def test_real_isolated_cleanup_resumes_exact_directory_retirement(
    monkeypatch: pytest.MonkeyPatch, cleanup_kind: str, fixed_root_missing: bool,
) -> None:
    """真实隔离父链在删除后同步失败时可接续；任何固定根丢失仍不能退休原恢复记录。"""
    with tempfile.TemporaryDirectory(prefix="lyraflock-kb-cleanup-", dir="/tmp") as temporary:
        approved = Path(temporary)
        (approved / "runs" / _OPERATION_REF).mkdir(parents=True, mode=0o700)
        with bind_isolated_deployment_paths_v1(
            approved_test_root=approved, run_ref=_OPERATION_REF,
            instance_resources=WORKBENCH_RESOURCES,
        ) as deployment:
            input_root = deployment.host_path(task_engine_adapter._TASK_INPUT_ROOT)
            result_root = deployment.host_path(task_engine_adapter._TASK_RESULT_ROOT)
            secret_root = deployment.host_path(task_engine_adapter._TASK_SECRET_ROOT)
            for root in (input_root, result_root, secret_root):
                root.mkdir(parents=True, mode=0o700)
            runtime, result = input_root / _OPERATION_REF, result_root / _OPERATION_REF
            runtime.mkdir(mode=0o700)
            result.mkdir(mode=0o700)
            files = (runtime / "input.json", runtime / "producer-context.json")
            for path in (*files, result / "result.json"):
                path.write_bytes(b"input")
                path.chmod(0o400)
            original_sync = os.fsync
            root_identity = os.stat(input_root)
            failed = False

            def fail_input_retirement_sync(descriptor: int) -> None:
                nonlocal failed
                if not failed and os.path.samestat(root_identity, os.fstat(descriptor)):
                    failed = True
                    raise OSError("interrupted input retirement sync")
                original_sync(descriptor)

            monkeypatch.setattr(os, "fsync", fail_input_retirement_sync)

            def cleanup() -> None:
                if cleanup_kind == "direct":
                    PosixDockerOneShotHostTaskEngineV1._cleanup_direct_runtime_v1(  # noqa: SLF001
                        runtime, files, remove_directory=True, deployment_paths=deployment,
                    )
                elif cleanup_kind == "observer":
                    task_engine_adapter._cleanup_exact_observer_directory_v1(  # noqa: SLF001
                        runtime, owner_pairs=frozenset({(0, 0)}),
                        members=tuple((path.name, frozenset({(0, 0)}), 0o400) for path in files),
                        deployment_paths=deployment,
                    )
                else:
                    task_engine_adapter._remove_task_runtime_files_v1(  # noqa: SLF001
                        *files, runtime, None, result, task_input=_regular_task_input_v1(),
                        secret_directory=secret_root / _OPERATION_REF, secret_ids=(), secret_owner_uid=0,
                        secret_owner_gid=0, produced_secret_directory=None, produced_secret_ids=(),
                        keep_result=False, deployment_paths=deployment,
                    )

            with pytest.raises((OSError, LocalLauncherFailure)):
                cleanup()
            assert failed and not runtime.exists()
            if fixed_root_missing:
                input_root.rename(input_root.with_name("detached-input"))
                with pytest.raises((OSError, LocalLauncherFailure)):
                    cleanup()
            else:
                cleanup()
                assert not runtime.exists()
                if cleanup_kind == "adopted":
                    assert not result.exists()


@pytest.mark.skipif(
    os.name != "posix" or getattr(os, "geteuid", lambda: -1)() != 0,
    reason="需要 POSIX root 父目录句柄",
)
@pytest.mark.parametrize("failure_point", ["parent-entry", "parent-exit"])
@pytest.mark.requires_root
def test_production_retirement_reports_exact_unlink_fact_after_parent_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_point: str,
) -> None:
    """生产父目录缺失不能证明 owner 已退休；真实删除后的父换名仍保留删除事实。"""
    root, detached = tmp_path / "state", tmp_path / "detached-state"
    root.mkdir(mode=0o700)
    owner, sidecar = root / "owner.json", root / "owner.container-id"
    owner.write_bytes(b"owner")
    sidecar.write_bytes(b"sidecar")
    if failure_point == "parent-entry":
        root.rename(detached)
    else:
        unlink = os.unlink

        def unlink_then_rebind(leaf: str, *, dir_fd: int) -> None:
            unlink(leaf, dir_fd=dir_fd)
            root.rename(detached)

        monkeypatch.setattr(os, "unlink", unlink_then_rebind)
    with pytest.raises(_DirectRecoveryRecordCleanupFailureV1) as failure:
        PosixDockerOneShotHostTaskEngineV1._cleanup_direct_recovery_record_v1(owner, sidecar)  # noqa: SLF001
    assert failure.value.record_retired is (failure_point == "parent-exit")
    assert (detached / owner.name).exists() is (failure_point == "parent-entry")
    assert (detached / sidecar.name).exists()


@pytest.mark.skipif(
    sys.platform != "linux" or getattr(os, "geteuid", lambda: -1)() != 0,
    reason="需要 Linux root 父目录与发布能力",
)
@pytest.mark.parametrize("operation", ["mkdir", "publish", "publish-borrowed"])
@pytest.mark.requires_root
def test_parent_dup_failure_releases_only_owned_descriptors(
    monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    """复制失败立即退出自有父链；异常回溯仍存活时，借入 FD 继续由调用方持有。"""
    with tempfile.TemporaryDirectory(prefix="lyraflock-kb-parent-dup-", dir="/tmp") as temporary:
        approved = Path(temporary)
        parent = approved / "runs" / _OPERATION_REF / "parent"
        parent.mkdir(parents=True, mode=0o700)
        target = parent / "leaf"
        with (
            bind_isolated_deployment_paths_v1(
                approved_test_root=approved, run_ref=_OPERATION_REF, instance_resources=WORKBENCH_RESOURCES,
            ) as deployment,
            ExitStack() as caller_resources,
        ):
            borrowed_parent = None
            if operation == "publish-borrowed":
                borrowed_parent, _leaf = caller_resources.enter_context(deployment.open_host_parent(target))
            dup_sources: list[int] = []

            def fail_dup(descriptor: int) -> int:
                dup_sources.append(descriptor)
                raise OSError(errno.EMFILE, "injected parent duplication failure")

            monkeypatch.setattr(os, "dup", fail_dup)
            with pytest.raises(OSError) as failure:
                if operation == "mkdir":
                    _task_files._mkdir_exact_v1(target, 0o700, deployment_paths=deployment)  # noqa: SLF001
                else:
                    _task_files._publish_create_new_v1(  # noqa: SLF001
                        target, b"payload", 0o600,
                        deployment_paths=deployment, parent_descriptor=borrowed_parent,
                    )
            assert failure.value.errno == errno.EMFILE
            assert failure.value.__traceback__ is not None
            assert len(dup_sources) == 1 and not target.exists()
            if borrowed_parent is None:
                with pytest.raises(OSError) as closed:
                    os.fstat(dup_sources[0])
                assert closed.value.errno == errno.EBADF
            else:
                assert dup_sources == [borrowed_parent]
                assert os.path.samestat(os.fstat(borrowed_parent), parent.stat())


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() != 0,
    reason="requires Linux O_TMPFILE/linkat/flock with a root-owned directory",
)
@pytest.mark.requires_root
def test_direct_atomic_publish_exposes_only_complete_locked_final(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """写入暂停期间没有命名文件；发布后最终文件完整且 owner 锁可转移。"""

    state_root = tmp_path / "task-state"
    state_root.mkdir(mode=0o700)
    record_path = state_root / f"direct-{_OPERATION_REF}.json"
    payload = b'{"complete":true}'
    write_entered = threading.Event()
    allow_write = threading.Event()
    original_write = _task_files._write_descriptor_payload_v1  # noqa: SLF001
    owner_closers: list[Callable[[], None]] = []
    failures: list[BaseException] = []

    def paused_write(descriptor: int, selected_payload: bytes) -> None:
        write_entered.set()
        if not allow_write.wait(5):
            raise TimeoutError("test release")
        original_write(descriptor, selected_payload)

    def publish() -> None:
        try:
            owner_closers.append(
                _task_files._publish_locked_direct_recovery_record_v1(  # noqa: SLF001
                    record_path, payload
                ).close
            )
        except BaseException as error:
            failures.append(error)

    monkeypatch.setattr(_task_files, "_write_descriptor_payload_v1", paused_write)
    publisher = threading.Thread(target=publish)
    publisher.start()
    assert write_entered.wait(5)
    assert list(state_root.iterdir()) == []
    allow_write.set()
    publisher.join(5)

    assert not publisher.is_alive()
    assert failures == []
    assert record_path.read_bytes() == payload
    assert len(owner_closers) == 1
    competitor = os.open(record_path, os.O_RDONLY | os.O_CLOEXEC)
    try:
        assert not _task_files._try_lock_descriptor_v1(competitor)  # noqa: SLF001
        owner_closers.pop()()
        assert _task_files._try_lock_descriptor_v1(competitor)  # noqa: SLF001
    finally:
        os.close(competitor)
        for close_owner in owner_closers:
            close_owner()
        record_path.unlink(missing_ok=True)


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() != 0,
    reason="requires Linux O_TMPFILE/linkat with root-owned directories",
)
@pytest.mark.requires_root
def test_direct_atomic_publish_retires_inode_when_state_root_is_replaced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """link 前后目录路径换绑时，旧 dirfd 内也不得遗留不可发现账本。"""

    state_root = tmp_path / "task-state"
    state_root.mkdir(mode=0o700)
    detached_root = tmp_path / "detached-state"
    replacement_root = tmp_path / "replacement-state"
    replacement_root.mkdir(mode=0o700)
    record_path = state_root / f"direct-{_OPERATION_REF}.json"
    # 负向类型测试：刻意注入不满足静态接口的运行时输入以验证拒绝边界。
    original_link = _task_files._link_unnamed_inode_at_v1  # type: ignore[attr-defined]

    def replace_parent_then_link(source_descriptor: int, parent_descriptor: int, target_name: str) -> None:
        state_root.rename(detached_root)
        replacement_root.rename(state_root)
        original_link(source_descriptor, parent_descriptor, target_name)

    monkeypatch.setattr(_task_files, "_link_unnamed_inode_at_v1",
        replace_parent_then_link,
    )

    with pytest.raises(OSError, match="published file identity"):
        _task_files._publish_locked_direct_recovery_record_v1(  # noqa: SLF001
            record_path,
            b'{"complete":true}',
        )

    assert list(state_root.iterdir()) == []
    assert list(detached_root.iterdir()) == []


@pytest.mark.parametrize("failure_point", ["owner-unlink", "owner-fsync", "sidecar-unlink", "sidecar-fsync"])
def test_partial_retirement_reports_the_actual_owner_fact_to_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_point: str,
) -> None:
    """每个退休步骤失败后，引擎得到已发生的删除事实，不把尾债重新解释为 owner 存活。"""
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    owner, sidecar = state / "owner.json", state / "owner.container-id"
    owner.write_bytes(b"owner")
    sidecar.write_bytes(b"sidecar")
    deployment = _emulate_bound_parent_io(tmp_path, monkeypatch)
    unlink_at, sync_descriptor = os.unlink, os.fsync
    sync_count = 0

    def fail_unlink_at(leaf: str, *, dir_fd: int) -> None:
        if ((failure_point == "owner-unlink" and leaf == owner.name)
                or (failure_point == "sidecar-unlink" and leaf == sidecar.name)):
            raise PermissionError("injected retirement failure")
        unlink_at(leaf, dir_fd=dir_fd)

    def fail_descriptor_sync(descriptor: int) -> None:
        nonlocal sync_count
        sync_count += 1
        if ((failure_point == "owner-fsync" and sync_count == 1)
                or (failure_point == "sidecar-fsync" and sync_count == 2)):
            raise OSError("injected directory sync failure")
        sync_descriptor(descriptor)

    monkeypatch.setattr(os, "unlink", fail_unlink_at)
    monkeypatch.setattr(os, "fsync", fail_descriptor_sync)
    with pytest.raises(_DirectRecoveryRecordCleanupFailureV1) as failure:
        PosixDockerOneShotHostTaskEngineV1._cleanup_direct_recovery_record_v1(  # noqa: SLF001
            owner, sidecar, deployment_paths=deployment,
        )
    assert failure.value.record_retired is (failure_point != "owner-unlink")
    assert owner.exists() is (failure_point == "owner-unlink")
    assert sidecar.exists() is (failure_point != "sidecar-fsync")


@pytest.mark.parametrize("failure_point", ["owner-parent-entry", "owner-parent-exit", "owner-parent-exit-missing"])
def test_isolated_retirement_keeps_unlink_fact_when_parent_verification_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_point: str,
) -> None:
    """隔离父目录后验失败继续传播；真实 owner 删除不能被重记为尚未删除，也不能继续删 sidecar。"""
    owner, sidecar = tmp_path / "owner.json", tmp_path / "owner.container-id"
    owner.write_bytes(b"owner")
    sidecar.write_bytes(b"sidecar")
    events: list[str] = []

    class FailingParentVerification:
        approved_root = object()

        @contextmanager
        def open_host_parent(
            self, path: Path, *, parent_owner_pairs: frozenset[tuple[int, int]] | None = None,
        ) -> Iterator[tuple[int, str]]:
            events.append("parent-entry:" + path.name)
            if path == owner and failure_point == "owner-parent-entry":
                raise FileNotFoundError("original parent unavailable")
            yield 37, path.name
            if path == owner:
                if failure_point == "owner-parent-exit-missing":
                    raise FileNotFoundError("original parent disappeared after unlink")
                raise OSError("original parent changed after unlink")

    original_unlink = os.unlink

    def unlink_leaf(path: str, *, dir_fd: int) -> None:
        assert dir_fd == 37
        original_unlink(tmp_path / path)
        events.append("unlink:" + path)

    def sync_parent(descriptor: int) -> None:
        assert descriptor == 37
        events.append("sync")

    monkeypatch.setattr(os, "unlink", unlink_leaf)
    monkeypatch.setattr(os, "fsync", sync_parent)
    monkeypatch.setattr(_task_files, "_fsync_directory_path_v1", lambda _path: events.append("path-sync"))
    with pytest.raises(_DirectRecoveryRecordCleanupFailureV1) as failure:
        PosixDockerOneShotHostTaskEngineV1._cleanup_direct_recovery_record_v1(  # noqa: SLF001
            # 故障注入替身：让父身份核验失败，确认恢复材料不会被无授权退休。
            owner, sidecar, deployment_paths=cast(DeploymentPathsV1, FailingParentVerification()),
        )
    retired = failure_point != "owner-parent-entry"
    assert failure.value.record_retired is retired
    assert owner.exists() is (not retired)
    assert sidecar.exists()
    assert events == (["parent-entry:owner.json", "unlink:owner.json", "sync"] if retired
                      else ["parent-entry:owner.json"])
