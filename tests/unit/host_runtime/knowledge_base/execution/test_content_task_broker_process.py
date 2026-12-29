"""验证 content-task broker 的 FD5 锁交接与 operation 根崩溃恢复。"""

from __future__ import annotations

import importlib.util
import os
import signal
import socket
import stat
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from knowledge_base.adapters.execution import content_task_broker_process as process
from knowledge_base.adapters.execution import linux_task_engine as task_engine
from knowledge_base.domain.build.build_broker import IMPORT_BUILD_WORKER_GID_V1
from knowledge_base.domain.execution.local_launcher import LocalLauncherFailure
from knowledge_base.domain.import_processing.import_operation_identity import ImportOperationIdentityV1
from runtime_control.docker import DockerExecutorFailure, PosixBoundedDockerExecutorV1

_OPERATION_REF = "018f0a12-3456-7001-8000-000000000001"
_STARTED_NS = 1_000_000_000
_DEADLINE_NS = _STARTED_NS + 691_200 * 1_000_000_000

_requires_linux_root_flock = pytest.mark.skipif(
    sys.platform != "linux"
    or os.geteuid() != 0
    or os.getegid() != 0
    or importlib.util.find_spec("fcntl") is None,
    reason="需要 root Linux 的 dirfd、chown 与 flock",
)


def _supports_locked_spawn_platform() -> bool:
    if os.name != "posix" or not hasattr(os, "uname"):
        return False
    try:
        libc_version = os.confstr("CS_GNU_LIBC_VERSION")
    except (OSError, ValueError):
        return False
    return os.uname().machine == "x86_64" and isinstance(libc_version, str) and libc_version.startswith("glibc ")


_requires_locked_spawn_platform = pytest.mark.skipif(
    not _supports_locked_spawn_platform(),
    reason="需要锁定的 glibc x86_64 posix_spawn ABI",
)


def _operation() -> ImportOperationIdentityV1:
    return ImportOperationIdentityV1(
        operation_ref=_OPERATION_REF,
        parent_started_boottime_ns=_STARTED_NS,
        parent_deadline_boottime_ns=_DEADLINE_NS,
    )


def _stage_operation_root(
    runtime_root: Path,
    operation: ImportOperationIdentityV1,
    *,
    worker_gid: int = IMPORT_BUILD_WORKER_GID_V1,
    payload: bytes | None = None,
) -> tuple[Path, Path]:
    """建立真实 dirfd 清理使用的精确权限与属主。"""

    runtime_root.mkdir(mode=0o700)
    os.chown(runtime_root, 0, 0)
    os.chmod(runtime_root, 0o700)
    operation_directory = runtime_root / operation.operation_ref
    operation_directory.mkdir(mode=0o710)
    os.chown(operation_directory, 0, worker_gid)
    os.chmod(operation_directory, 0o710)
    identity_path = operation_directory / "operation-identity.json"
    identity_path.write_bytes(operation.canonical_bytes if payload is None else payload)
    os.chown(identity_path, 0, worker_gid)
    os.chmod(identity_path, 0o440)
    return operation_directory, identity_path


@pytest.fixture
def cleanup_runtime_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """用 root:root 核清理次序；固定 UID/GID 数值由独立身份边界用例覆盖。"""

    monkeypatch.setattr(process, "IMPORT_BUILD_WORKER_GID_V1", 0)
    monkeypatch.setattr(process, "DOCUMENT_PARSER_UID_V1", 0)
    monkeypatch.setattr(process, "DOCUMENT_PARSER_GID_V1", 0)
    monkeypatch.setattr(process, "_require_managed_runtime_root_v1", lambda _root, **_deployment: None)
    return tmp_path / "content-task-broker"


def _nested_owner(operation: ImportOperationIdentityV1) -> process.ContentTaskBrokerNestedContainerOwnerV1:
    task_ref = "018f0a12-3456-7002-8000-000000000002"
    return process.ContentTaskBrokerNestedContainerOwnerV1(
        operation_ref=operation.operation_ref,
        operation_identity_digest=operation.digest,
        task_code="kb-parser-once",
        task_ref=task_ref,
        image_reference="lyraflock-kb/docling-worker@sha256:" + "a" * 64,
        labels={
            "com.lyraflock-kb.candidate-lock-digest": "sha256:" + "b" * 64,
            "com.lyraflock-kb.operation-ref": operation.operation_ref,
            "com.lyraflock-kb.task-code": "kb-parser-once",
            "com.lyraflock-kb.task-ref": task_ref,
        },
        container_id="c" * 64,
    )


def test_spawn_projects_identity_lock_to_fixed_fd5_and_closes_every_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证派生进程把身份锁投影到固定 fd5，并关闭全部源描述符。"""
    duplicates = iter((10, 11, 12, 13))
    closed: list[int] = []
    projected: list[tuple[tuple[int, int], ...]] = []
    projected_masks: list[set[signal.Signals]] = []

    monkeypatch.setattr(process, "_require_spawn_platform_v1", lambda: None)
    monkeypatch.setattr(process, "_duplicate_cloexec_v1", lambda _descriptor: next(duplicates))

    def spawn(**values: object) -> process._PosixSpawnOutcomeV1:  # noqa: SLF001
        # 故障注入替身：参数矩阵以运行时对象保存，测试再投影为子进程绑定序列。
        projected.append(cast(tuple[tuple[int, int], ...], values["descriptor_bindings"]))
        # 故障注入替身：参数矩阵以运行时对象保存，测试再投影为信号掩码。
        projected_masks.append(cast(set[signal.Signals], values["child_signal_mask"]))
        return process._PosixSpawnOutcomeV1(4242, None)  # noqa: SLF001

    monkeypatch.setattr(process, "_posix_spawn_with_chdir_v1", spawn)
    monkeypatch.setattr(os, "close", closed.append)

    result = process._spawn_v1(  # noqa: SLF001
        operation_directory=Path("/run/lyraflock-kb/content-task-broker") / _OPERATION_REF,
        identity_descriptor=3,
        control_descriptor=4,
        identity_lock_descriptor=5,
        authority_descriptor=6,
        child_signal_mask={signal.SIGTERM},
    )

    assert result.pid == 4242
    assert result.source_close_error is None
    assert projected == [((10, 3), (11, 4), (12, 5), (13, 6))]
    assert projected_masks == [{signal.SIGTERM}]
    assert closed == [13, 12, 11, 10]


@_requires_locked_spawn_platform
def test_real_spawn_restores_child_signal_mask_and_projects_fd3_to_fd5(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """验证真实派生恢复子进程信号掩码，并把 fd3 精确投影至 fd5。"""
    launcher = tmp_path / "broker-launch-probe"
    launcher.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        "for fd in 3 4 5; do test -e /proc/self/fd/$fd; done\n"
        "while read -r key value rest; do\n"
        "  if test \"$key\" = \"SigBlk:\"; then printf '%s' \"$value\" > child-signal-mask; exit 0; fi\n"
        "done < /proc/self/status\n"
        "exit 1\n",
        encoding="utf-8",
    )
    launcher.chmod(0o700)
    monkeypatch.setattr(process, "_LAUNCHER", launcher)
    base_descriptor = os.open(os.devnull, os.O_RDONLY | os.O_CLOEXEC)
    sources: list[int] = []
    previous_mask = signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
    try:
        sources = [process._duplicate_cloexec_v1(base_descriptor) for _ in range(3)]  # noqa: SLF001
        # 故障注入替身：仅为断言 fork 后掩码而收窄捕获的运行时参数。
        child_mask = cast(
            set[signal.Signals],
            signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM}),
        )
        outcome = process._posix_spawn_with_chdir_v1(  # noqa: SLF001
            working_directory=tmp_path,
            descriptor_bindings=tuple(zip(sources, (3, 4, 5), strict=True)),
            child_signal_mask=child_mask,
        )
        waited_pid, status = os.waitpid(outcome.pid, 0)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        process._close_descriptors_v1(*sources)  # noqa: SLF001
        os.close(base_descriptor)

    assert waited_pid == outcome.pid
    assert os.waitstatus_to_exitcode(status) == 0
    assert outcome.file_actions_cleanup_error is None
    blocked_mask = int((tmp_path / "child-signal-mask").read_text(encoding="ascii"), 16)
    assert blocked_mask & (1 << (int(signal.SIGTERM) - 1)) == 0


def test_ownership_signal_mask_restores_exact_previous_mask_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 owner 转移保护只恢复一次进入前的精确信号掩码。"""
    restored: list[tuple[int, set[signal.Signals]]] = []
    setmask = getattr(signal, "SIG_SETMASK", 2)
    monkeypatch.setattr(signal, "SIG_SETMASK", setmask, raising=False)
    monkeypatch.setattr(
        signal,
        "pthread_sigmask",
        lambda how, mask: restored.append((how, mask)),
        raising=False,
    )
    owner = process._OwnershipSignalMaskV1({signal.SIGTERM})  # noqa: SLF001

    owner.restore()
    owner.restore()

    assert restored == [(setmask, {signal.SIGTERM})]


@pytest.mark.skipif(os.name != "posix", reason="需要 pthread_sigmask")
def test_ownership_transfer_blocks_only_the_parent_critical_section() -> None:
    """验证 owner 转移信号阻塞仅覆盖父进程临界区。"""
    before = signal.pthread_sigmask(signal.SIG_BLOCK, set())
    owner = process._block_ownership_transfer_signals_v1()  # noqa: SLF001
    try:
        during = signal.pthread_sigmask(signal.SIG_BLOCK, set())
        assert {signal.SIGINT, signal.SIGTERM}.issubset(during)
        assert owner.previous == before
    finally:
        owner.restore()

    assert signal.pthread_sigmask(signal.SIG_BLOCK, set()) == before


def test_async_transfer_cleanup_attempts_every_unowned_parent_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证异步转移失败会尝试关闭每个尚未移交的父进程源句柄。"""
    events: list[str] = []

    class _ControlSource:
        def close(self) -> None:
            events.append("control")
            raise OSError("control close")

    def close_descriptor(descriptor: int) -> None:
        events.append(f"fd:{descriptor}")
        if descriptor == 10:
            raise OSError("descriptor close")

    monkeypatch.setattr(os, "close", close_descriptor)
    failure = process._close_optional_spawn_parent_sources_v1(  # noqa: SLF001
        # 故障注入替身：控制源关闭抛出 OSError，验证其余描述符仍会尝试关闭。
        cast(socket.socket, _ControlSource()),
        10,
        11,
    )

    assert isinstance(failure, OSError)
    assert str(failure) == "control close"
    assert events == ["control", "fd:10", "fd:11"]


@_requires_linux_root_flock
@pytest.mark.requires_root
def test_factory_debt_accepts_exact_root_already_retired_by_external_reconcile(
    cleanup_runtime_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """外部对账已移除精确根后，父目录同步完成才允许工厂收口清理债务。"""
    operation = _operation()
    runtime_root = cleanup_runtime_root
    operation_directory, identity_path = _stage_operation_root(runtime_root, operation, worker_gid=0)
    control_descriptor, peer_descriptor = os.pipe()
    os.close(peer_descriptor)
    with os.fdopen(control_descriptor, "rb") as control:
        handle = process._PosixContentTaskBrokerProcessHandleV1(  # noqa: SLF001
            pid=4242,
            operation_directory=operation_directory,
            _control=cast(socket.socket, control),
            _operation=operation,
            _runtime_root_snapshot=os.lstat(runtime_root),
            _operation_directory_snapshot=os.lstat(operation_directory),
            _operation_identity_snapshot=os.lstat(identity_path),
            _boottime_ns=lambda: _STARTED_NS + 1,
            _wait_status=0,
        )
        factory = process.PosixContentTaskBrokerProcessFactoryV1(
            runtime_root=runtime_root,
            boottime_ns=lambda: _STARTED_NS + 1,
        )
        factory._cleanup_debts.append(handle)  # noqa: SLF001
        runtime_snapshot = runtime_root.stat()
        original_sync = os.fsync
        sync_failed = True
        parent_sync_attempts = 0

        def sync_parent(descriptor: int) -> None:
            nonlocal parent_sync_attempts
            if os.path.samestat(runtime_snapshot, os.fstat(descriptor)):
                parent_sync_attempts += 1
                if sync_failed:
                    raise OSError("runtime directory sync failed")
            original_sync(descriptor)

        monkeypatch.setattr(os, "fsync", sync_parent)
        with pytest.raises(LocalLauncherFailure, match="^content_task_broker_cleanup_failed$"):
            process.reconcile_content_task_broker_operation_root_v1(runtime_root, operation)
        assert not operation_directory.exists()
        assert parent_sync_attempts == 1
        for _ in range(2):
            with pytest.raises(LocalLauncherFailure, match="^content_task_broker_cleanup_failed$") as failure:
                factory._drain_cleanup_debts_v1()  # noqa: SLF001
            assert isinstance(failure.value.__cause__, LocalLauncherFailure)
            assert failure.value.__cause__.failure_code == "content_task_broker_cleanup_failed"
            assert factory._cleanup_debts == [handle]  # noqa: SLF001
            assert handle._operation_root_cleaned is False  # noqa: SLF001
            assert handle._operation_directory_removed is True  # noqa: SLF001
        with pytest.raises(LocalLauncherFailure, match="^content_task_broker_cleanup_failed$"):
            process.reconcile_content_task_broker_operation_root_v1(runtime_root, operation)
        assert parent_sync_attempts == 4
        sync_failed = False
        factory._drain_cleanup_debts_v1()  # noqa: SLF001
        assert parent_sync_attempts == 5
        assert control.closed

    assert factory._cleanup_debts == []  # noqa: SLF001
    assert handle._operation_root_cleaned is True  # noqa: SLF001
    assert handle._operation_directory_removed is True  # noqa: SLF001


@pytest.mark.parametrize("socket_name", ("parser.sock", ".parser.sock.pending"))
@_requires_linux_root_flock
@pytest.mark.requires_root
def test_reconcile_preserves_nested_owner_until_exact_recovery_succeeds(
    cleanup_runtime_root: Path,
    socket_name: str,
) -> None:
    """nested Docker 清理失败不能先销毁 owner、operation identity 或 operation 根。"""

    operation = _operation()
    runtime_root = cleanup_runtime_root
    operation_directory, identity_path = _stage_operation_root(runtime_root, operation, worker_gid=0)
    nested_directory = operation_directory / "nested-container-owner"
    nested_directory.mkdir(mode=0o700)
    owner = _nested_owner(operation)
    owner_without_container = replace(owner, container_id=None)
    owner_path = nested_directory / "owner.json"
    pending_path = nested_directory / ".owner.json.pending"
    owner_path.write_bytes(owner_without_container.canonical_bytes)
    owner_path.chmod(0o400)
    pending_path.write_bytes(owner.canonical_bytes)
    pending_path.chmod(0o400)
    parser_root = operation_directory / "document-parser"
    parser_task = parser_root / owner.task_ref
    parser_task.mkdir(parents=True)
    for directory in (parser_root, parser_task):
        directory.chmod(0o710)
    parser_socket_root = parser_task / "socket"
    parser_socket_root.mkdir(mode=0o2710)
    parser_socket_root.chmod(0o2710)
    (parser_task / "invocation.json").write_bytes(b"{}")
    (parser_task / "invocation.json").chmod(0o400)
    (parser_task / "credential").write_bytes(b"credential")
    (parser_task / "credential").chmod(0o400)
    parser_socket_path = parser_socket_root / socket_name
    os.mknod(parser_socket_path, stat.S_IFSOCK | 0o660)
    parser_socket_path.chmod(0o660)

    def fail_recovery(
        _owner: process.ContentTaskBrokerNestedContainerOwnerV1,
        _bind_container_id: Callable[[str], process.ContentTaskBrokerNestedContainerOwnerV1],
    ) -> None:
        raise RuntimeError("Docker daemon unavailable")

    def remember_recovery(
        recovered_owner: process.ContentTaskBrokerNestedContainerOwnerV1,
        _bind_container_id: Callable[[str], process.ContentTaskBrokerNestedContainerOwnerV1],
    ) -> None:
        recovered.append(recovered_owner)

    with pytest.raises(LocalLauncherFailure) as failure:
        process.reconcile_content_task_broker_operation_root_v1(runtime_root, operation, fail_recovery)

    assert failure.value.failure_code == "content_task_broker_cleanup_failed"
    assert owner_path.read_bytes() == owner_without_container.canonical_bytes
    assert pending_path.read_bytes() == owner.canonical_bytes
    assert identity_path.read_bytes() == operation.canonical_bytes
    assert (parser_task / "credential").is_file()
    assert parser_socket_path.is_socket()
    assert operation_directory.is_dir()

    recovered: list[process.ContentTaskBrokerNestedContainerOwnerV1] = []
    unknown_member = parser_task / "unexpected-member"
    unknown_member.write_bytes(b"must-not-delete")
    with pytest.raises(LocalLauncherFailure) as failure_after_recovery:
        process.reconcile_content_task_broker_operation_root_v1(runtime_root, operation, remember_recovery)

    assert failure_after_recovery.value.failure_code == "content_task_broker_operation_identity_changed"
    assert recovered == [owner]
    assert owner_path.read_bytes() == owner.canonical_bytes
    assert not pending_path.exists()
    assert identity_path.read_bytes() == operation.canonical_bytes
    unknown_member.unlink()

    process.reconcile_content_task_broker_operation_root_v1(runtime_root, operation, remember_recovery)

    assert recovered == [owner, owner]
    assert not operation_directory.exists()


@_requires_linux_root_flock
@pytest.mark.requires_root
def test_reconcile_persists_recovered_nested_full_id_before_runtime_cleanup(
    cleanup_runtime_root: Path,
) -> None:
    """无 ID owner 找到唯一容器后先落账，后置失败重启仍可按 full ID 收尾。"""

    operation = _operation()
    runtime_root = cleanup_runtime_root
    operation_directory, identity_path = _stage_operation_root(runtime_root, operation, worker_gid=0)
    nested_directory = operation_directory / "nested-container-owner"
    nested_directory.mkdir(mode=0o700)
    owner = replace(_nested_owner(operation), container_id=None)
    owner_path = nested_directory / "owner.json"
    owner_path.write_bytes(owner.canonical_bytes)
    owner_path.chmod(0o400)
    parser_root = operation_directory / "document-parser"
    parser_root.mkdir()
    parser_root.chmod(0o710)
    unknown = parser_root / "unexpected-member"
    unknown.write_bytes(b"preserve")
    recovered: list[process.ContentTaskBrokerNestedContainerOwnerV1] = []

    def recover_and_bind(
        selected: process.ContentTaskBrokerNestedContainerOwnerV1,
        bind_container_id: Callable[[str], process.ContentTaskBrokerNestedContainerOwnerV1],
    ) -> None:
        recovered.append(selected)
        if selected.container_id is None:
            bound = bind_container_id("c" * 64)
            assert bound.container_id == "c" * 64

    with pytest.raises(LocalLauncherFailure) as failure:
        process.reconcile_content_task_broker_operation_root_v1(runtime_root, operation, recover_and_bind)

    assert failure.value.failure_code == "content_task_broker_operation_identity_changed"
    assert process._parse_nested_owner_record_v1(owner_path.read_bytes()).container_id == "c" * 64  # noqa: SLF001
    assert identity_path.read_bytes() == operation.canonical_bytes
    unknown.unlink()
    process.reconcile_content_task_broker_operation_root_v1(runtime_root, operation, recover_and_bind)

    assert [item.container_id for item in recovered] == [None, "c" * 64]
    assert not operation_directory.exists()


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX directory descriptors")
@pytest.mark.parametrize("publish_completed", (False, True), ids=("write-interrupted", "replace-interrupted"))
def test_nested_full_id_pending_is_never_exposed_half_written(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    publish_completed: bool,
) -> None:
    """匿名写失败无 pending；命名后失败只留下完整可解析的 full-ID owner。"""

    nested_directory = tmp_path / "nested-container-owner"
    nested_directory.mkdir()
    unbound = replace(_nested_owner(_operation()), container_id=None)
    bound = replace(unbound, container_id="c" * 64)
    owner_path = nested_directory / "owner.json"
    owner_path.write_bytes(unbound.canonical_bytes)
    descriptor = os.open(nested_directory, os.O_RDONLY | os.O_DIRECTORY)

    def injected_publish(directory_descriptor: int, name: str, payload: bytes) -> None:
        if not publish_completed:
            raise OSError("anonymous write interrupted")
        pending_descriptor = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o400,
            dir_fd=directory_descriptor,
        )
        try:
            offset = 0
            while offset < len(payload):
                written = os.write(pending_descriptor, payload[offset:])
                if written <= 0:
                    raise OSError("short test write")
                offset += written
            os.fsync(pending_descriptor)
        finally:
            os.close(pending_descriptor)

    monkeypatch.setattr(process, "_publish_nested_pending_inode_v1", injected_publish)
    if publish_completed:
        def fail_replace(*_args: object, **_kwargs: object) -> None:
            raise OSError("crash")

        monkeypatch.setattr(os, "replace", fail_replace)
    try:
        with pytest.raises(LocalLauncherFailure) as failure:
            process._replace_nested_owner_record_v1(  # noqa: SLF001
                descriptor,
                payload=bound.canonical_bytes,
            )
    finally:
        os.close(descriptor)

    assert failure.value.failure_code == "content_task_broker_cleanup_failed"
    assert owner_path.read_bytes() == unbound.canonical_bytes
    pending_path = nested_directory / ".owner.json.pending"
    if publish_completed:
        assert process._parse_nested_owner_record_v1(pending_path.read_bytes()) == bound  # noqa: SLF001
    else:
        assert not pending_path.exists()


@pytest.mark.parametrize("publish_crash_pair", (True, False), ids=("exact-pair", "single-hardlink"))
@_requires_linux_root_flock
@pytest.mark.requires_root
def test_reconcile_only_accepts_exact_binding_publish_hardlink_pair(
    cleanup_runtime_root: Path,
    *,
    publish_crash_pair: bool,
) -> None:
    """原子发布双名同 inode 可收尾，单名外链不能扩大删除边界。"""

    operation = _operation()
    runtime_root = cleanup_runtime_root
    operation_directory, identity_path = _stage_operation_root(runtime_root, operation, worker_gid=0)
    binding_root = operation_directory / "binding-verification-records"
    binding_root.mkdir(mode=0o700)
    final = binding_root / f"clamav-signature-bundle-{_OPERATION_REF}.json"
    pending = binding_root / f".clamav-signature-bundle-{_OPERATION_REF}.json.pending"
    final.write_bytes(b"binding")
    final.chmod(0o440)
    linked = pending if publish_crash_pair else runtime_root / "outside-hardlink"
    os.link(final, linked)

    if publish_crash_pair:
        process.reconcile_content_task_broker_operation_root_v1(runtime_root, operation)
        assert not operation_directory.exists()
        return

    with pytest.raises(LocalLauncherFailure) as failure:
        process.reconcile_content_task_broker_operation_root_v1(runtime_root, operation)

    assert failure.value.failure_code == "content_task_broker_operation_identity_changed"
    assert identity_path.read_bytes() == operation.canonical_bytes
    assert final.is_file()
    assert linked.is_file()


def test_engine_nested_recovery_requires_one_exact_candidate_or_full_id_absence() -> None:
    """direct owner 只消费 ledger 的 full ID；未知 create 空清单必须保留债务。"""

    class _Executor:
        def __init__(self) -> None:
            self.candidates: tuple[str, ...] = ()
            self.removed: list[str] = []
            self.verified: list[str] = []
            self.already_absent = False

        def find_owned_container_ids(self, *, image_reference: str, labels: object) -> tuple[str, ...]:
            del image_reference, labels
            return self.candidates

        def remove_and_require_absent(self, container_id: str) -> bool:
            self.removed.append(container_id)
            return True

        def verify_owned_container_identity(self, container_id: str, **_identity: object) -> None:
            self.verified.append(container_id)
            if self.already_absent:
                raise DockerExecutorFailure("container_owner_lookup_unavailable")

        def is_container_absent(self, container_id: str) -> bool:
            assert container_id == "c" * 64
            return self.already_absent

    executor = _Executor()
    engine = object.__new__(task_engine.PosixDockerOneShotHostTaskEngineV1)
    # 故障注入替身：executor 只覆盖子容器恢复测试使用的方法。
    engine._docker_executor = cast(PosixBoundedDockerExecutorV1, executor)  # noqa: SLF001
    owner = _nested_owner(_operation())

    def reject_unexpected_bind(_container_id: str) -> process.ContentTaskBrokerNestedContainerOwnerV1:
        raise AssertionError("bound owner must not be rebound")

    engine._recover_nested_content_task_container_v1(owner, reject_unexpected_bind)  # noqa: SLF001
    assert executor.verified == ["c" * 64]
    assert executor.removed == ["c" * 64]

    executor.already_absent = True
    engine._recover_nested_content_task_container_v1(owner, reject_unexpected_bind)  # noqa: SLF001
    assert executor.verified == ["c" * 64, "c" * 64]
    assert executor.removed == ["c" * 64]

    unknown_owner = replace(owner, container_id=None)
    with pytest.raises(LocalLauncherFailure) as failure:
        engine._recover_nested_content_task_container_v1(unknown_owner, reject_unexpected_bind)  # noqa: SLF001
    assert failure.value.failure_code == "content_task_broker_cleanup_failed"
    assert executor.verified == ["c" * 64, "c" * 64]
    assert executor.removed == ["c" * 64]

    executor.already_absent = False
    executor.candidates = ("d" * 64,)
    bound: list[str] = []

    def bind_recovered(container_id: str) -> process.ContentTaskBrokerNestedContainerOwnerV1:
        bound.append(container_id)
        return replace(unknown_owner, container_id=container_id)

    engine._recover_nested_content_task_container_v1(unknown_owner, bind_recovered)  # noqa: SLF001
    assert bound == ["d" * 64]
    assert executor.verified[-1] == "d" * 64
    assert executor.removed[-1] == "d" * 64


@_requires_linux_root_flock
@pytest.mark.requires_root
def test_reconcile_noops_when_absent_and_retires_exact_or_empty_cleanup_debt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """验证对账对缺失根幂等，并只清退身份精确或空的清理债务。"""
    operation = _operation()
    runtime_root = tmp_path / "content-task-broker"
    runtime_root.mkdir(mode=0o700)
    os.chown(runtime_root, 0, 0)
    os.chmod(runtime_root, 0o700)
    monkeypatch.setattr(process, "_require_managed_runtime_root_v1", lambda _root, **_deployment: None)

    process.reconcile_content_task_broker_operation_root_v1(runtime_root, operation)

    runtime_root.rmdir()
    operation_directory, _identity_path = _stage_operation_root(runtime_root, operation)
    process.reconcile_content_task_broker_operation_root_v1(runtime_root, operation)
    assert not operation_directory.exists()

    runtime_root.rmdir()
    operation_directory, identity_path = _stage_operation_root(runtime_root, operation)
    identity_path.unlink()
    process.reconcile_content_task_broker_operation_root_v1(runtime_root, operation)
    assert not operation_directory.exists()


@_requires_linux_root_flock
@pytest.mark.requires_root
def test_fd5_same_ofd_blocks_reconcile_until_worker_copy_closes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """验证工作进程持有同一 OFD 的 fd5 时，对账必须等待其副本关闭。"""
    operation = _operation()
    runtime_root = tmp_path / "content-task-broker"
    operation_directory, identity_path = _stage_operation_root(runtime_root, operation)
    monkeypatch.setattr(process, "_require_managed_runtime_root_v1", lambda _root, **_deployment: None)
    parent_descriptor = process._open_locked_operation_identity_v1(  # noqa: SLF001
        identity_path,
        expected_runtime_root=os.lstat(runtime_root),
        expected_operation_directory=os.lstat(operation_directory),
        expected_snapshot=os.lstat(identity_path),
        expected_payload=operation.canonical_bytes,
    )
    worker_descriptor = os.dup(parent_descriptor)
    os.close(parent_descriptor)
    try:
        with pytest.raises(LocalLauncherFailure) as busy:
            process.reconcile_content_task_broker_operation_root_v1(runtime_root, operation)
        assert busy.value.failure_code == "content_task_broker_operation_busy"
        assert operation_directory.is_dir()
        assert identity_path.is_file()
    finally:
        os.close(worker_descriptor)

    process.reconcile_content_task_broker_operation_root_v1(runtime_root, operation)
    assert not operation_directory.exists()


@pytest.mark.parametrize("drift", ["canonical", "member"])
@_requires_linux_root_flock
@pytest.mark.requires_root
def test_reconcile_preserves_identity_drift(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    drift: str,
) -> None:
    """验证运行根身份漂移时对账保留现场并拒绝误删。"""
    operation = _operation()
    runtime_root = tmp_path / "content-task-broker"
    payload = operation.canonical_bytes
    if drift == "canonical":
        payload = payload[:-1] + (b" " if payload[-1:] != b" " else b"\n")
    operation_directory, identity_path = _stage_operation_root(
        runtime_root,
        operation,
        payload=payload,
    )
    if drift == "member":
        unexpected = operation_directory / "unexpected"
        unexpected.write_bytes(b"x")
    monkeypatch.setattr(process, "_require_managed_runtime_root_v1", lambda _root, **_deployment: None)

    with pytest.raises(LocalLauncherFailure) as failure:
        process.reconcile_content_task_broker_operation_root_v1(runtime_root, operation)

    assert failure.value.failure_code == "content_task_broker_operation_identity_changed"
    assert operation_directory.is_dir()
    assert identity_path.is_file()
