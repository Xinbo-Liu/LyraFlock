"""持久构建唤醒的代次、轮转与规范编码行为。"""

from __future__ import annotations

import errno
import json
import os
import secrets
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path

import pytest

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.build import build_wake as _build_wake
from knowledge_base.adapters.execution import task_runtime_files as _task_files
from knowledge_base.adapters.execution.deployment_paths import (
    PRODUCTION_DEPLOYMENT_PATHS_V1,
    bind_isolated_deployment_paths_v1,
)
from knowledge_base.domain.execution.local_launcher import LocalLauncherFailure, ManagementFollowUpV1
from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES

_REFS = [f"018f0a12-345{i}-7abc-8123-456789abcdef" for i in range(8)]


_ROOT_POSIX = pytest.mark.skipif(
    os.name != "posix" or getattr(os, "geteuid", lambda: -1)() != 0,
    reason="真实删除需要 root:root 父目录及只读树清理权限",
)


@pytest.mark.requires_root
@_ROOT_POSIX
@pytest.mark.parametrize("deployment", ["production", "isolated"])
@pytest.mark.parametrize("replace_at", ["lock-acquired", "temporary-published", "ack-read"])
def test_build_wake_directory_rebinding_does_not_mutate_replacement_tree(
    monkeypatch: pytest.MonkeyPatch, deployment: str, replace_at: str,
) -> None:
    """等锁、替换或 ACK 期间换绑目录时，只能操作原目录，不能触碰同名新树。"""
    import fcntl

    operation_ref = _REFS[2]
    with tempfile.TemporaryDirectory(prefix="lyraflock-kb-wake-", dir="/tmp") as temporary, ExitStack() as guards:
        approved = Path(temporary)
        paths = PRODUCTION_DEPLOYMENT_PATHS_V1
        if deployment == "isolated":
            (approved / "runs" / _REFS[0]).mkdir(parents=True, mode=0o700)
            paths = guards.enter_context(bind_isolated_deployment_paths_v1(
                approved_test_root=approved, run_ref=_REFS[0],
                instance_resources=WORKBENCH_RESOURCES,
            ))
            state_root = paths.host_path(_build_wake._TASK_STATE_ROOT)
        else:
            state_root = approved / "state"
        state_root.mkdir(parents=True, mode=0o700)
        marker_name = operation_ref + ".build-wake.json"
        _build_wake._publish_build_wake_marker_v1(operation_ref, state_root=state_root, deployment_paths=paths)
        detached = state_root.with_name(state_root.name + "-original")
        replacement = state_root.with_name(state_root.name + "-replacement")
        replacement.mkdir(mode=0o700)
        replacement_payload = _build_wake._build_wake_marker_bytes_v1(operation_ref, 9, 1)
        (replacement / marker_name).write_bytes(replacement_payload)
        (replacement / marker_name).chmod(0o400)
        temporary_name = marker_name + ".tmp.0123456789abcdef"
        (replacement / temporary_name).write_bytes(b"replacement temporary")
        borrowed: int | None = None
        if deployment == "isolated" and replace_at == "temporary-published":
            from knowledge_base.adapters.governance.application_transition import open_application_maintenance_lock_v1

            held = open_application_maintenance_lock_v1(state_root, paths)
            assert held is not None and held.value is not None
            guards.callback(held.close)
            borrowed = held.value
            original_lock = fcntl.flock

            def nonblocking_lock(descriptor: int, operation: int) -> None:
                # 借入路径若退回另一 OFD，保留真实竞争并立即报告，避免阻塞复核。
                original_lock(descriptor, operation | fcntl.LOCK_NB if operation == fcntl.LOCK_EX else operation)

            monkeypatch.setattr(fcntl, "flock", nonblocking_lock)

        def rebind() -> None:
            state_root.rename(detached)
            replacement.rename(state_root)

        if replace_at == "lock-acquired":
            original_lock = fcntl.flock

            def lock_then_rebind(descriptor: int, operation: int) -> None:
                original_lock(descriptor, operation)
                if operation == fcntl.LOCK_EX:
                    rebind()

            monkeypatch.setattr(fcntl, "flock", lock_then_rebind)
        elif replace_at == "temporary-published":
            publish = _task_files._publish_create_new_v1

            def publish_then_rebind(*args: object, **kwargs: object) -> None:
                # 故障注入替身：透传真实发布参数，再换绑父目录以验证发布后的身份复核。
                publish(*args, **kwargs)  # type: ignore[arg-type]
                rebind()

            monkeypatch.setattr(_task_files, "_publish_create_new_v1", publish_then_rebind)
            monkeypatch.setattr(secrets, "token_hex", lambda _size: "0123456789abcdef")
        else:
            read = _build_wake._read_build_wake_marker_v1

            def read_then_rebind(*args: object, **kwargs: object) -> tuple[int, int]:
                # 故障注入替身：透传真实读取参数，再换绑父目录以验证读取后的身份复核。
                result = read(*args, **kwargs)  # type: ignore[arg-type]
                rebind()
                return result

            monkeypatch.setattr(_build_wake, "_read_build_wake_marker_v1", read_then_rebind)
        with pytest.raises((OSError, LocalLauncherFailure)):
            if replace_at == "ack-read":
                _build_wake.ack_build_wake_marker_v1(
                    operation_ref, expected_generation=1, state_root=state_root, deployment_paths=paths,
                )
            else:
                _build_wake._publish_build_wake_marker_v1(
                    operation_ref, state_root=state_root, deployment_paths=paths,
                    locked_parent_descriptor=borrowed,
                )
        assert (state_root / marker_name).read_bytes() == replacement_payload
        assert (state_root / temporary_name).read_bytes() == b"replacement temporary"
        assert not (detached / temporary_name).exists()
        if replace_at == "ack-read":
            assert not (detached / marker_name).exists()
        else:
            assert json.loads((detached / marker_name).read_bytes())["generation"] == (
                2 if replace_at == "temporary-published" else 1
            )
        if borrowed is not None:
            assert os.path.samestat(detached.stat(), os.fstat(borrowed))
            competing = os.open(detached, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(competing)


@pytest.mark.requires_root
@_ROOT_POSIX
@pytest.mark.parametrize("descriptor_state", ["wrong-inode", "closed"])
def test_build_wake_rejects_invalid_borrowed_directory(
    tmp_path: Path, descriptor_state: str,
) -> None:
    """借入句柄必须仍打开且绑定目标目录；失败不关闭调用方仍有效的句柄。"""
    state_root, other = tmp_path / "state", tmp_path / "other"
    state_root.mkdir(mode=0o700)
    other.mkdir(mode=0o700)
    borrowed = os.open(
        state_root if descriptor_state == "closed" else other, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC,
    )
    if descriptor_state == "closed":
        os.close(borrowed)
    try:
        with pytest.raises((OSError, LocalLauncherFailure)) as failure:
            _build_wake._publish_build_wake_marker_v1(
                _REFS[2], state_root=state_root, deployment_paths=PRODUCTION_DEPLOYMENT_PATHS_V1,
                locked_parent_descriptor=borrowed,
            )
        if descriptor_state == "closed":
            assert isinstance(failure.value, OSError) and failure.value.errno == errno.EBADF
        else:
            assert str(failure.value) == "broker_build_wake_directory_invalid"
            assert os.path.samestat(other.stat(), os.fstat(borrowed))
        assert list(state_root.iterdir()) == []
    finally:
        if descriptor_state != "closed":
            os.close(borrowed)


@pytest.mark.requires_root
@_ROOT_POSIX
def test_build_wake_recovery_rotates_past_first_thirty_two_markers(tmp_path: Path) -> None:
    """同名 systemd Start 即使被合并，标记仍留存；积压超过批量上限时尾部可前进。"""

    from knowledge_base.adapters.build.build_wake import ack_build_wake_marker_v1, recover_build_wake_markers_v1

    state_root = tmp_path / "state"
    state_root.mkdir(mode=0o700)
    operation_refs = [f"018f0a12-{0x3450 + index:04x}-7abc-8123-456789abcdef" for index in range(40)]
    for index, operation_ref in enumerate(operation_refs):
        marker = state_root / f"{operation_ref}.build-wake.json"
        marker.write_bytes(canonical_json_bytes_v1({
            "schema_version": 1, "operation_ref": operation_ref,
            "generation": 1, "next_retry_at_ns": str(index),
        }))
        marker.chmod(0o400)
    wakes: list[str] = []

    def merged_start(follow_up: ManagementFollowUpV1) -> None:
        wakes.append(follow_up.operation_ref)

    assert recover_build_wake_markers_v1(merged_start, state_root=state_root) == ()
    assert len(wakes) == 32 and all((state_root / f"{ref}.build-wake.json").exists() for ref in wakes)
    assert recover_build_wake_markers_v1(merged_start, state_root=state_root) == ()
    assert set(wakes) == set(operation_refs)
    for operation_ref in operation_refs:
        ack_build_wake_marker_v1(operation_ref, expected_generation=1, state_root=state_root)
    assert not list(state_root.iterdir())


@pytest.mark.requires_root
@_ROOT_POSIX
def test_build_wake_defer_and_ack_preserve_new_receipt_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """旧处理器的 pending 反馈或终态 ACK 均不能遮蔽随后完成的清理收据。"""


    state_root = tmp_path / "state"
    state_root.mkdir(mode=0o700)
    operation_ref = _REFS[2]
    now = [1_000_000_000_000]
    monkeypatch.setattr(time, "time_ns", lambda: now[0])
    _build_wake._publish_build_wake_marker_v1(
        operation_ref, state_root=state_root,
        deployment_paths=PRODUCTION_DEPLOYMENT_PATHS_V1,
    )
    assert _build_wake.read_build_wake_generation_v1(operation_ref, state_root=state_root) == 1
    marker = state_root / f"{operation_ref}.build-wake.json"
    now[0] += 10_000_000_000
    _build_wake.defer_build_wake_marker_v1(operation_ref, expected_generation=1, state_root=state_root)
    assert json.loads(marker.read_bytes())["next_retry_at_ns"] == str(now[0] + 600_000_000_000)
    now[0] += 60_000_000_000
    idle_attempts: list[str] = []
    assert _build_wake.recover_build_wake_markers_v1(
        lambda followup: idle_attempts.append(followup.operation_ref), state_root=state_root,
    ) == ()
    assert idle_attempts == []
    _build_wake._publish_build_wake_marker_v1(
        operation_ref, state_root=state_root,
        deployment_paths=PRODUCTION_DEPLOYMENT_PATHS_V1,
    )
    assert _build_wake.read_build_wake_generation_v1(operation_ref, state_root=state_root) == 2
    assert json.loads(marker.read_bytes())["next_retry_at_ns"] == str(now[0] + 55_000_000_000)
    _build_wake.defer_build_wake_marker_v1(operation_ref, expected_generation=1, state_root=state_root)
    _build_wake.ack_build_wake_marker_v1(operation_ref, expected_generation=1, state_root=state_root)
    assert json.loads(marker.read_bytes())["next_retry_at_ns"] == str(now[0] + 55_000_000_000)
    assert _build_wake.recover_build_wake_markers_v1(lambda _followup: None, state_root=state_root) == ()
    retry_at_ns = now[0] + 55_000_000_000
    assert json.loads(marker.read_bytes())["next_retry_at_ns"] == str(retry_at_ns)
    now[0] += 54_000_000_000
    assert _build_wake.recover_build_wake_markers_v1(lambda _followup: None, state_root=state_root) == ()
    assert json.loads(marker.read_bytes())["next_retry_at_ns"] == str(retry_at_ns)
    now[0] += 1_000_000_000
    attempts: list[str] = []
    assert _build_wake.recover_build_wake_markers_v1(
        lambda followup: attempts.append(followup.operation_ref), state_root=state_root,
    ) == ()
    assert attempts == [operation_ref]
    parent_snapshot = state_root.stat()
    original_sync = os.fsync
    sync_attempts = 0

    def sync_ack_parent(descriptor: int) -> None:
        nonlocal sync_attempts
        assert os.path.samestat(parent_snapshot, os.fstat(descriptor))
        sync_attempts += 1
        if sync_attempts <= 2:
            raise OSError("build wake directory sync failed")
        original_sync(descriptor)

    monkeypatch.setattr(os, "fsync", sync_ack_parent)
    for _ in range(2):
        with pytest.raises(OSError, match="build wake directory sync failed"):
            _build_wake.ack_build_wake_marker_v1(operation_ref, expected_generation=2, state_root=state_root)
        assert not marker.exists()
    _build_wake.ack_build_wake_marker_v1(operation_ref, expected_generation=2, state_root=state_root)
    assert sync_attempts == 3
    assert not marker.exists()


def test_build_wake_marker_epoch_nanoseconds_have_canonical_decimal_encoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 epoch 纳秒超出 JSON 安全整数时仍可往返，异常编码不得读取。"""

    from knowledge_base.domain.execution.local_launcher import LocalLauncherFailure

    operation_ref = _REFS[2]
    now_ns = time.time_ns()
    assert now_ns > 2**53
    payload = _build_wake._build_wake_marker_bytes_v1(operation_ref, 1, now_ns)
    assert json.loads(payload)["next_retry_at_ns"] == str(now_ns)
    monkeypatch.setattr(_task_files, "_read_owned_file_at_v1", lambda *_args, **_kwargs: payload)
    assert _build_wake._read_build_wake_marker_v1(
        Path("unused"), operation_ref, parent_descriptor=37,
    ) == (1, now_ns)
    for malformed in ("01", "-1", "9223372036854775808", True, now_ns):
        invalid = json.dumps({
            "schema_version": 1, "operation_ref": operation_ref,
            "generation": 1, "next_retry_at_ns": malformed,
        }, separators=(",", ":"), sort_keys=True).encode()
        monkeypatch.setattr(_task_files, "_read_owned_file_at_v1", lambda *_args, _payload=invalid, **_kwargs: _payload)
        with pytest.raises(LocalLauncherFailure, match="broker_build_wake_identity_invalid"):
            _build_wake._read_build_wake_marker_v1(
                Path("unused"), operation_ref, parent_descriptor=37,
            )
    invalid_generation = json.dumps({
        "schema_version": 1, "operation_ref": operation_ref,
        "generation": 2**53, "next_retry_at_ns": str(now_ns),
    }, separators=(",", ":"), sort_keys=True).encode()
    monkeypatch.setattr(_task_files, "_read_owned_file_at_v1", lambda *_args, **_kwargs: invalid_generation,
    )
    with pytest.raises(LocalLauncherFailure, match="broker_build_wake_identity_invalid"):
        _build_wake._read_build_wake_marker_v1(
            Path("unused"), operation_ref, parent_descriptor=37,
        )


@pytest.mark.requires_root
@_ROOT_POSIX
def test_build_wake_marker_real_epoch_publish_and_recover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """真实宿主纳秒经首次发布和维护重落盘均保持可读。"""


    state_root = tmp_path / "state"
    state_root.mkdir(mode=0o700)
    operation_ref = _REFS[2]
    _build_wake._publish_build_wake_marker_v1(
        operation_ref, state_root=state_root, deployment_paths=PRODUCTION_DEPLOYMENT_PATHS_V1,
    )
    marker = state_root / f"{operation_ref}.build-wake.json"
    first_due = json.loads(marker.read_bytes())["next_retry_at_ns"]
    assert isinstance(first_due, str) and int(first_due) > 2**53
    attempts: list[str] = []
    assert _build_wake.recover_build_wake_markers_v1(
        lambda followup: attempts.append(followup.operation_ref), state_root=state_root,
    ) == ()
    assert attempts == []
    monkeypatch.setattr(time, "time_ns", lambda: int(first_due))
    assert _build_wake.recover_build_wake_markers_v1(
        lambda followup: attempts.append(followup.operation_ref), state_root=state_root,
    ) == ()
    assert attempts == [operation_ref]
    retried_due = json.loads(marker.read_bytes())["next_retry_at_ns"]
    assert isinstance(retried_due, str) and int(retried_due) > int(first_due)
    assert _build_wake.read_build_wake_generation_v1(operation_ref, state_root=state_root) == 1
