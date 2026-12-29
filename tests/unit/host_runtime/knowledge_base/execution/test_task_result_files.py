"""验证专用结果目录、记录的原子发布和异常文件保留。"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_TASK_RESULT_ROOT_PATH
from host_filesystem.file_identity import link_unnamed_inode_at_v1
from knowledge_base.adapters.execution import linux_launcher
from knowledge_base.adapters.execution import linux_task_engine as engine
from knowledge_base.adapters.execution import task_records as _records
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1
from knowledge_base.domain.execution.local_launcher import LocalLauncherFailure
from knowledge_base.workers import one_shot_files
from tests.unit.knowledge_base.governance import _access_change_repository_test_support as fixtures

_RESULT_DIRECTORY = str(KNOWLEDGE_TASK_RESULT_ROOT_PATH)


@pytest.mark.skipif(os.name != "posix", reason="稳定文件读取使用 POSIX 身份")
def test_fixed_worker_input_rechecks_open_file_identity(tmp_path: Path) -> None:
    """同一文件可完整读取；读取期间换名，即使内容相同也拒绝交付。"""
    path = tmp_path / "input.json"
    raw = b'{"input":"sealed"}'
    path.write_bytes(raw)
    path.chmod(0o444)
    assert one_shot_files.read_fixed_worker_file_v1(path, 256, owner_uid=os.geteuid()) == raw
    replacement = tmp_path / "replacement"
    replacement.write_bytes(raw)
    replacement.chmod(0o444)
    with (
        pytest.raises(ValueError, match="one_shot_input_file_changed"),
        one_shot_files.open_fixed_worker_file_v1(path, 256, owner_uid=os.geteuid()) as stream,
    ):
        replacement.replace(path)
        assert stream.read() == raw


@pytest.fixture
def result_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """仅替代测试目录的受信父能力，叶文件、权限及所有后续 FD 操作使用真实 Linux。"""
    if os.name != "posix" or os.geteuid() != 0:
        pytest.skip("真实 root 的文件身份和 dir_fd 需要 Linux")
    directory = tmp_path / "result"
    directory.mkdir(mode=0o700)
    os.chown(directory, 10027, 10027)

    @contextmanager
    def parent(path: Path, **_options: object) -> Iterator[tuple[SimpleNamespace, str]]:
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            yield SimpleNamespace(descriptor=fd), path.name
        finally:
            os.close(fd)

    monkeypatch.setattr(engine, "open_trusted_root_parent_v1", parent)
    return directory


@pytest.mark.requires_root
@pytest.mark.parametrize("failure", [None, "write", "sync", "publish"])
def test_worker_record_is_published_only_after_complete_durable_write(
    result_root: Path, monkeypatch: pytest.MonkeyPatch, failure: str | None,
) -> None:
    """短写可完整拼接；任一发布前故障不留下半份记录，既有结果绝不被覆盖。"""
    payload = b'{"result":"complete"}'
    name = "authoritative-observation.json" if failure == "sync" else "result.json"
    result = result_root / name
    open_descriptors: set[int] = set()
    real_open, real_write, real_fsync, real_close = os.open, os.write, os.fsync, os.close
    real_publish = link_unnamed_inode_at_v1
    writes = 0

    def open_result(path: str, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        descriptor = real_open(result_root if path == _RESULT_DIRECTORY else path, flags, mode, dir_fd=dir_fd)
        open_descriptors.add(descriptor)
        return descriptor

    def close_result(descriptor: int) -> None:
        """只核验本次发布取得的句柄，避免其他对象回收干扰泄漏断言。"""
        assert descriptor in open_descriptors
        real_close(descriptor)
        open_descriptors.remove(descriptor)

    def write(fd: int, data: bytes) -> int:
        nonlocal writes
        assert not result.exists()
        writes += 1
        if failure == "write" and writes == 2:
            raise OSError("injected write failure")
        return real_write(fd, data[:3])

    def sync(fd: int) -> None:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            assert not result.exists()
            if failure == "sync":
                raise OSError("injected sync failure")
        real_fsync(fd)

    def publish(fd: int, parent: int, leaf: str) -> None:
        assert not result.exists()
        if failure == "publish":
            raise OSError("injected publish failure")
        real_publish(fd, parent, leaf)

    monkeypatch.setattr(one_shot_files, "os", SimpleNamespace(
        **{**vars(os), "open": open_result, "close": close_result, "write": write, "fsync": sync},
    ))
    monkeypatch.setattr(one_shot_files, "link_unnamed_inode_at_v1", publish)
    if failure is not None:
        with pytest.raises(OSError, match="injected"):
            one_shot_files.write_fixed_worker_record_v1(payload, observation=name != "result.json")
        assert list(result_root.iterdir()) == []
    else:
        one_shot_files.write_fixed_worker_record_v1(payload, observation=False)
        assert result.read_bytes() == payload
        assert stat.S_IMODE(result.stat().st_mode) == 0o400 and result.stat().st_nlink == 1
        monkeypatch.setattr(one_shot_files, "os", SimpleNamespace(
            **{**vars(os), "open": open_result, "close": close_result},
        ))
        monkeypatch.setattr(one_shot_files, "link_unnamed_inode_at_v1", real_publish)
        with pytest.raises(FileExistsError):
            one_shot_files.write_fixed_worker_record_v1(b'{"result":"replacement"}', observation=False)
        assert result.read_bytes() == payload
    assert not open_descriptors


@pytest.mark.requires_root
@pytest.mark.parametrize("interrupted", [False, True])
def test_unprivileged_worker_publication_survives_process_interruption(
    result_root: Path, interrupted: bool,
) -> None:
    """真实 worker UID 无额外 capability 可发布；中途退出由内核释放匿名文件，恢复看到缺失。"""
    parent = os.open(result_root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        pid = os.fork()
        if pid == 0:
            try:
                os.setgroups([])
                os.setgid(10027)
                os.setuid(10027)
                real_open, real_write = os.open, os.write
                writes = 0

                def open_result(path: str, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
                    if path == _RESULT_DIRECTORY:
                        return os.dup(parent)
                    return real_open(path, flags, mode, dir_fd=dir_fd)

                def write(fd: int, data: bytes) -> int:
                    nonlocal writes
                    writes += 1
                    if interrupted and writes == 2:
                        os._exit(79)
                    return real_write(fd, data[:3])

                patch = pytest.MonkeyPatch()
                patch.setattr(
                    one_shot_files, "os", SimpleNamespace(**{**vars(os), "open": open_result, "write": write}),
                )
                one_shot_files.write_fixed_worker_record_v1(b'{"result":"complete"}', observation=False)
                os._exit(0)
            except BaseException:
                os._exit(78)
        _, status = os.waitpid(pid, 0)
    finally:
        os.close(parent)
    assert os.waitstatus_to_exitcode(status) == (79 if interrupted else 0)
    if interrupted:
        assert list(result_root.iterdir()) == []
        assert engine._producer_result_state_v1(result_root / "result.json").value == "absent"
    else:
        assert (result_root / "result.json").read_bytes() == b'{"result":"complete"}'
        assert (result_root / "result.json").stat().st_uid == 10027


def _verify(directory: Path, *, missing_ok: bool = False) -> None:
    """沿私有结果目录核对记录名、所有者和稳定父链。"""
    engine._require_result_directory_v1(
        directory, owner_pairs=frozenset({(10027, 10027)}), result_name="result.json",
        missing_ok=missing_ok, deployment_paths=PRODUCTION_DEPLOYMENT_PATHS_V1,
    )


@pytest.mark.requires_root
@pytest.mark.parametrize("mutation", ["none", "extra", "changed_after_open", "fifo_after_check"])
def test_producer_result_fd_rejects_extra_files_and_rechecks_record(
    result_root: Path, mutation: str,
) -> None:
    """真实结果 FD 读取已发布记录；额外文件及 ACK 前换绑均拒绝并保留现场。"""
    task = fixtures._task()
    directory = result_root / task.outbox_ref
    directory.mkdir(mode=0o700)
    os.chown(directory, 10027, 10027)
    result = directory / "result.json"
    result.write_bytes(b'{"complete":true}')
    os.chown(result, 10027, 10027)
    result.chmod(0o400)
    visits: list[str] = []

    def verify() -> None:
        """在读取和确认期间复核结果目录，检测迟到的文件变化。"""
        visits.append("read")
        _verify(directory)
        if mutation == "fifo_after_check" and len(visits) == 1:
            result.unlink()
            os.mkfifo(result, 0o400)

    if mutation == "extra":
        (directory / "body.txt").write_text("unexpected body")
    if mutation in {"extra", "fifo_after_check"}:
        with pytest.raises(LocalLauncherFailure, match="broker_producer_result_invalid"):
            linux_launcher._open_broker_producer_result_v1(result_root, task.outbox_ref, verify_directory=verify)
    else:
        descriptor = linux_launcher._open_broker_producer_result_v1(
            result_root, task.outbox_ref, verify_directory=verify,
        )
        try:
            assert os.read(descriptor.descriptor, 1024) == result.read_bytes()
            if mutation == "changed_after_open":
                (directory / "input.json").symlink_to(result)
                with pytest.raises((OSError, LocalLauncherFailure)):
                    linux_launcher._verify_producer_result_descriptor_v1(descriptor)
            else:
                linux_launcher._verify_producer_result_descriptor_v1(descriptor)
                assert visits == ["read", "read", "read"]
        finally:
            os.close(descriptor.descriptor)
    if mutation == "fifo_after_check":
        assert stat.S_ISFIFO(result.lstat().st_mode)
    else:
        assert result.read_bytes() == b'{"complete":true}'


@pytest.mark.requires_root
@pytest.mark.parametrize("mutation", ["symlink", "hardlink", "owner", "mode", "extra"])
def test_invalid_result_is_preserved(result_root: Path, mutation: str) -> None:
    """结果文件身份或目录成员异常时保留证据，清理调用方必须先解决异常。"""
    result = result_root / "result.json"
    result.write_bytes(b'{"complete":true}')
    result.chmod(0o400)
    os.chown(result, 10027, 10027)
    if mutation == "symlink":
        result.rename(result_root / "original")
        result.symlink_to(result_root / "original")
    elif mutation == "hardlink":
        os.link(result, result_root.parent / "retained.json")
    elif mutation == "owner":
        os.chown(result, 10028, 10028)
    elif mutation == "mode":
        result.chmod(0o600)
    else:
        (result_root / "unregistered.json").touch()
    with pytest.raises(OSError):
        _verify(result_root, missing_ok=True)
    assert result.is_symlink() == (mutation == "symlink") and result.exists()


def test_result_mount_allows_sibling_secret_output_and_rejects_overlap(tmp_path: Path) -> None:
    """写入凭据的结果和 Secret 独立挂载；父目录覆盖或结果内嵌挂载一律拒绝。"""
    result, secret, source = tmp_path / "result", tmp_path / "secret", tmp_path / "input.json"
    mounts = [(result, _RESULT_DIRECTORY, True),
              (secret, "/run/lyraflock-kb/produced-secrets", True), (source, "/run/lyraflock-kb/input.json", False)]
    engine._require_result_mount_v1(result, mounts)
    for conflicting in ((source, "/run/lyraflock-kb", False),
                        (source, _RESULT_DIRECTORY + "/input.json", False), mounts[0]):
        with pytest.raises(ValueError, match="result .*mount|result mount overlap"):
            engine._require_result_mount_v1(result, [*mounts, conflicting])
    with pytest.raises(ValueError, match="result mount missing"):
        engine._require_result_mount_v1(result, mounts[1:])
    assert not result.exists()


def test_cleanup_before_result_directory_creation_has_no_side_effect(tmp_path: Path) -> None:
    """owner 发布后、结果目录尚未创建的中断可以只读收口。"""
    missing = tmp_path / "not-created-parent" / "result"
    _verify(missing, missing_ok=True)
    assert not missing.parent.exists()


@pytest.mark.skipif(os.name != "posix", reason="实际结果写入使用 Linux dir_fd")
@pytest.mark.parametrize("writer", ("producer", "observer", "diagnostic"))
def test_worker_result_is_written_directly_to_the_host_mounted_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writer: str,
) -> None:
    """只映射 engine 的唯一结果挂载根，真实创建单层结果并回读字节及 0400 单链身份。"""
    original_open = os.open

    def mounted_open(path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        if dir_fd is None:
            assert Path(path) == Path(_RESULT_DIRECTORY)
            return original_open(tmp_path, flags, mode)
        return original_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", mounted_open)
    payload = b'{"result":"independent"}'
    name = "authoritative-observation.json" if writer in {"observer", "diagnostic"} else "result.json"
    if writer == "diagnostic":
        one_shot_files.write_fixed_worker_record_v1(payload, observation=True)
    else:
        with one_shot_files.worker_result_writer_v1(
            task=fixtures._task(), artifact_digest="sha256:" + "a" * 64,
            result_profile_id="access-change-publish",
            observation_identity={"outbox_ref": fixtures._task().outbox_ref} if writer == "observer" else None,
        ) as report:
            report.succeed({"actual": "readback"})
        payload = (tmp_path / name).read_bytes()
        assert b'"record_digest":"sha256:' in payload and b'"actual":"readback"' in payload
    result = tmp_path / name
    value = result.stat()
    assert result.read_bytes() == payload
    assert (stat.S_IMODE(value.st_mode), value.st_nlink) == (0o400, 1)
    assert list(tmp_path.iterdir()) == [result]


def test_recovery_requires_original_full_input_digest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """同 outbox 的访问修订被替换时拒绝旧 owner；不存在输入也不能推导任意修订路径。"""
    task = fixtures._task()
    original_identity = _records.EngineTaskIdentityV1.from_task_input(task)
    path = tmp_path / "input.json"
    path.touch()
    monkeypatch.setattr(
        engine, "_read_stored_task_input_v1", lambda *_args, **_kwargs: fixtures._task(access_revision=8),
    )
    with pytest.raises(LocalLauncherFailure, match="broker_task_input_identity_mismatch"):
        engine._read_retiring_task_input_v1(
            path, original_identity, deployment_paths=PRODUCTION_DEPLOYMENT_PATHS_V1,
        )
    path.unlink()
    assert engine._read_retiring_task_input_v1(
        path, original_identity, deployment_paths=PRODUCTION_DEPLOYMENT_PATHS_V1,
    ) is None


@pytest.mark.requires_root
def test_result_root_rebound_before_cleanup_does_not_delete_old_or_new_tree(
    result_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """完成枚举后同名换绑必须在第一次 unlink 前拒绝，旧 FD 不授权碰新目录。"""
    (result_root / "result.json").write_bytes(b'{}')
    (result_root / "result.json").chmod(0o400)
    os.chown(result_root / "result.json", 10027, 10027)
    real_listdir = os.listdir
    old = result_root.with_name("old-result")

    def swap(path: int) -> list[str]:
        names = real_listdir(path)
        if not old.exists():
            result_root.rename(old)
            result_root.mkdir(mode=0o700)
        return names

    monkeypatch.setattr(os, "listdir", swap)
    with pytest.raises(OSError, match="result directory changed"):
        _verify(result_root, missing_ok=True)
    assert (old / "result.json").exists() and not list(result_root.iterdir())
