"""验证 root 导入交接的文件所有权、规范包复制和重放；所有副作用仅位于测试目录。"""

from __future__ import annotations

import errno
import io
import os
import stat
import sys
from collections.abc import Iterator
from hashlib import sha256
from pathlib import Path
from typing import NoReturn

import pytest

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.domain.import_processing.imports import ImmutableImportPackageV1
from lyraflock_server import import_publication
from lyraflock_server.import_publication import ImportPreparationError
from tests import import_preparation_test_support as import_support
from tests.import_preparation_test_support import PreparedInput

prepared_input = import_support.prepared_input

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="需要 Linux 的文件身份和目录同步语义")






@pytest.mark.parametrize("boundary", ["metadata", "stream"])
@pytest.mark.parametrize("failure_kind", ["io", "deadline"])
def test_source_open_failure_releases_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str, failure_kind: str,
) -> None:
    """打开成功后的元数据读取及流包装失败，必须先关闭原 FD，再传播同一个异常。"""
    source = tmp_path / "source.bin"
    source.write_bytes(b"content")
    original_open, original_fstat = os.open, os.fstat
    descriptors: list[int] = []
    failure = OSError("metadata_or_stream_failed") if failure_kind == "io" else TimeoutError("deadline")

    def opened(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        descriptor = original_open(path, flags, mode, dir_fd=dir_fd)
        if path == source:
            descriptors.append(descriptor)
        return descriptor

    def checked(descriptor: int) -> os.stat_result:
        if descriptor in descriptors:
            raise failure
        return original_fstat(descriptor)

    def wrapped(
        descriptor: int,
        mode: str = "r",
        buffering: int = -1,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
        closefd: bool = True,
    ) -> NoReturn:
        del mode, buffering, encoding, errors, newline, closefd
        if descriptor not in descriptors:
            raise AssertionError("测试只允许拦截本次 _open_source 拥有的文件描述符")
        raise failure

    leaked: list[int] = []
    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, "open", opened)
            patch.setattr(
                os,
                "fstat" if boundary == "metadata" else "fdopen",
                checked if boundary == "metadata" else wrapped,
            )
            with (
                pytest.raises(type(failure)) as captured,
                import_publication._open_source(source, os.getuid(), 7),
            ):
                pytest.fail("打开失败的文件不得交付给读取方")
        assert captured.value is failure
        assert len(descriptors) == 1
        for descriptor in descriptors:
            try:
                original_fstat(descriptor)
            except OSError as error:
                assert error.errno == errno.EBADF
            else:
                leaked.append(descriptor)
        assert leaked == [], "文件未交付成功时仍必须关闭已经打开的描述符"
        assert source.read_bytes() == b"content"
    finally:
        for descriptor in leaked:
            os.close(descriptor)


@pytest.mark.parametrize("invalid_kind", ["empty", "oversized", "owner", "hardlink", "symlink", "fifo"])
def test_source_file_identity_rejection_does_not_deliver_stream(
    tmp_path: Path, invalid_kind: str,
) -> None:
    """文件身份拒绝不需要 root 或完整导入包，特殊文件不得阻塞或交付读取句柄。"""
    source = tmp_path / "source.bin"
    source.write_bytes(b"content")
    owner = os.getuid()
    if invalid_kind == "empty":
        source.write_bytes(b"")
    elif invalid_kind == "oversized":
        source.write_bytes(b"content!")
    elif invalid_kind == "owner":
        owner += 1
    elif invalid_kind == "hardlink":
        os.link(source, source.with_name("alias"))
    else:
        source.unlink()
        if invalid_kind == "symlink":
            target = tmp_path / "other.bin"
            target.write_bytes(b"content")
            source.symlink_to(target)
        else:
            os.mkfifo(source)
    with (
        pytest.raises((ImportPreparationError, OSError)),
        import_publication._open_source(source, owner, 7),
    ):
        pytest.fail("不合格文件不得交付给读取方")


@pytest.mark.requires_root
def test_valid_copy_and_replay_preserve_canonical_bytes(prepared_input: PreparedInput) -> None:
    """复制及重放使用真实校验器，发布副本不受上传进程保留的写句柄影响。"""
    source_file = prepared_input.source / "document.pdf"
    with source_file.open("r+b") as writer:
        assert prepared_input.prepare() == prepared_input.package.manifest_digest
        target = prepared_input.target
        first_identity = (target / "document.pdf").stat().st_ino
        assert prepared_input.prepare() == prepared_input.package.manifest_digest
        assert (target / "document.pdf").stat().st_ino == first_identity
        writer.seek(0)
        writer.write(b"changed")
        writer.flush()
    assert (target / "document.pdf").read_bytes() == prepared_input.content
    assert (target / "manifest.json").read_bytes() == prepared_input.package.manifest_canonical_bytes
    assert stat.S_IMODE(target.stat().st_mode) == 0o750
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o440 for path in target.iterdir())
    assert list((prepared_input.inbox / ".staging").iterdir()) == []


@pytest.mark.requires_root
@pytest.mark.parametrize("extra_kind", ["file", "directory", "symlink"])
def test_replay_rejects_unlisted_target_entries_before_permission_changes(
    prepared_input: PreparedInput, monkeypatch: pytest.MonkeyPatch, extra_kind: str,
) -> None:
    """目标包多出任何未登记目录项时拒绝重放；不得先修权限再把不完整校验当作成功。"""
    prepared_input.prepare()
    target = prepared_input.target
    extra = target / "unlisted"
    if extra_kind == "file":
        extra.write_bytes(b"not-in-manifest")
    elif extra_kind == "directory":
        extra.mkdir()
    else:
        extra.symlink_to(target / "document.pdf")
    permission_changes: list[Path] = []

    def permission_change(path: Path, *_args: object, **_kwargs: object) -> None:
        permission_changes.append(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "chown", permission_change)
        patch.setattr(os, "chmod", permission_change)
        with pytest.raises(ImportPreparationError, match="upload_handoff_inventory_invalid"):
            prepared_input.prepare()
    assert permission_changes == []
    assert (target / "document.pdf").read_bytes() == prepared_input.content
    assert (target / "manifest.json").read_bytes() == prepared_input.package.manifest_canonical_bytes
    assert extra.exists()


@pytest.mark.requires_root
def test_replay_rejects_declared_size_mismatch_even_when_digest_matches(prepared_input: PreparedInput) -> None:
    """摘要对应真实字节但清单长度不符时，重放应与首次复制一样拒绝。"""
    import json

    raw = json.loads(prepared_input.package.manifest_canonical_bytes)
    raw["objects"][0]["size_bytes"] += 1
    del raw["manifest_digest"]
    raw["manifest_digest"] = "sha256:" + sha256(canonical_json_bytes_v1(raw)).hexdigest()
    package = ImmutableImportPackageV1.from_canonical_bytes(canonical_json_bytes_v1(raw))
    (prepared_input.source / "manifest.json").write_bytes(package.manifest_canonical_bytes)
    target = prepared_input.target
    target.mkdir(mode=0o750)
    (target / "manifest.json").write_bytes(package.manifest_canonical_bytes)
    (target / "document.pdf").write_bytes(prepared_input.content)
    with pytest.raises(ImportPreparationError, match="upload_handoff_target_size_invalid"):
        prepared_input.prepare(package=package)
    assert (target / "document.pdf").read_bytes() == prepared_input.content
    assert (target / "manifest.json").read_bytes() == package.manifest_canonical_bytes


@pytest.mark.requires_root
@pytest.mark.parametrize("replay", [False, True])
def test_handoff_syncs_final_permissions_and_package_entries(
    prepared_input: PreparedInput, monkeypatch: pytest.MonkeyPatch, replay: bool,
) -> None:
    """成功前同步最终文件权限、包目录项和发布父目录；正常重放也经过相同持久化边界。"""
    if replay:
        prepared_input.prepare()
    events: list[tuple[str, Path, int]] = []
    original_sync, original_rename = os.fsync, os.rename

    def sync(descriptor: int) -> None:
        path = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
        events.append(("sync", path, os.fstat(descriptor).st_mode))
        original_sync(descriptor)

    def rename(source: Path, target: Path) -> None:
        events.append(("rename", source, source.stat().st_mode))
        original_rename(source, target)

    monkeypatch.setattr(os, "fsync", sync)
    monkeypatch.setattr(os, "rename", rename)
    assert prepared_input.prepare() == prepared_input.package.manifest_digest
    file_syncs = [(path, mode) for kind, path, mode in events if kind == "sync" and stat.S_ISREG(mode)]
    assert len(file_syncs) == 2
    assert {path.name for path, _ in file_syncs} == {"manifest.json", "document.pdf"}
    assert all(stat.S_IMODE(mode) == 0o440 for _, mode in file_syncs)
    package_directory = file_syncs[0][0].parent
    assert [kind for kind, path, _ in events if path == package_directory] == (
        ["sync"] if replay else ["sync", "rename"])
    assert events[-1][0:2] == ("sync", prepared_input.inbox)
    assert stat.S_ISDIR(events[-1][2])
    assert all(path.parent == package_directory for path, _ in file_syncs)


@pytest.mark.requires_root
@pytest.mark.parametrize("replay", [False, True])
@pytest.mark.parametrize("boundary", ["payload", "manifest", "package_directory", "inbox"])
def test_handoff_sync_failure_never_reports_success_and_can_resume(
    prepared_input: PreparedInput, monkeypatch: pytest.MonkeyPatch, replay: bool, boundary: str,
) -> None:
    """真实同步故障保持失败；已发布副本保留，再次交接仍须完成同一同步而不是直接成功。"""
    if replay:
        prepared_input.prepare()
    original_sync = os.fsync
    failure = OSError("handoff_sync_failed")
    matched: list[Path] = []

    def sync(descriptor: int) -> None:
        path = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
        mode = os.fstat(descriptor).st_mode
        selected = (
            (boundary == "payload" and path.name == "document.pdf")
            or (boundary == "manifest" and path.name == "manifest.json")
            or (boundary == "package_directory" and stat.S_ISDIR(mode) and path != prepared_input.inbox)
            or (boundary == "inbox" and path == prepared_input.inbox)
        )
        if selected:
            matched.append(path)
            raise failure
        original_sync(descriptor)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", sync)
        with pytest.raises(OSError) as captured:
            prepared_input.prepare()
        assert captured.value is failure
        assert len(matched) == 1
        if replay or boundary == "inbox":
            assert prepared_input.target.is_dir()
            before = (prepared_input.target / "document.pdf").stat().st_ino
            with pytest.raises(OSError) as repeated:
                prepared_input.prepare()
            assert repeated.value is failure
            assert (prepared_input.target / "document.pdf").stat().st_ino == before
        else:
            assert not prepared_input.target.exists()
    assert list((prepared_input.inbox / ".staging").iterdir()) == []
    assert prepared_input.prepare() == prepared_input.package.manifest_digest
    assert (prepared_input.target / "document.pdf").read_bytes() == prepared_input.content
    assert (prepared_input.target / "manifest.json").read_bytes() == prepared_input.package.manifest_canonical_bytes


@pytest.mark.timeout(method="thread")
def test_actual_deadline_signal_closes_file_and_restores_process_timer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """直接投递真实 SIGALRM 而不等待到期，核对文件所有权和进程定时器均正常收尾。"""
    import signal

    source = tmp_path / "source.bin"
    source.write_bytes(b"content")
    previous_handler = signal.getsignal(signal.SIGALRM)
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)
    original_stat = os.fstat
    observed: list[int] = []

    def interrupt(descriptor: int) -> os.stat_result:
        if Path(os.readlink(f"/proc/self/fd/{descriptor}")) == source:
            observed.append(descriptor)
            signal.raise_signal(signal.SIGALRM)
        return original_stat(descriptor)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", interrupt)
        with (
            pytest.raises(TimeoutError, match="upload_handoff_deadline_exhausted"),
            import_publication.import_preparation_deadline(),
            import_publication._open_source(source, os.getuid(), 7),
        ):
            pytest.fail("到期中断后不得交付读取句柄")
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)
    assert signal.getsignal(signal.SIGALRM) == previous_handler
    assert len(observed) == 1
    with pytest.raises(OSError) as closed:
        original_stat(observed[0])
    assert closed.value.errno == errno.EBADF
    assert source.read_bytes() == b"content"


@pytest.mark.requires_root
@pytest.mark.parametrize("corruption", ["manifest", "payload", "symlink"])
def test_replay_rejects_corruption_before_sealing(
    prepared_input: PreparedInput, monkeypatch: pytest.MonkeyPatch, corruption: str,
) -> None:
    """摘要或文件身份未通过时，重放不得进入权限修改和同步阶段，也不得覆盖原证据。"""
    from unittest.mock import Mock

    prepared_input.prepare()
    target = prepared_input.target
    if corruption == "manifest":
        damaged = target / "manifest.json"
        damaged.write_bytes(b"{}")
    else:
        damaged = target / "document.pdf"
        if corruption == "payload":
            damaged.write_bytes(b"x" * len(prepared_input.content))
        else:
            damaged.unlink()
            damaged.symlink_to(prepared_input.source / "document.pdf")
    sealed = Mock(wraps=import_publication._seal_prepared_directory)
    monkeypatch.setattr(import_publication, "_seal_prepared_directory", sealed)
    with pytest.raises((ImportPreparationError, OSError)):
        prepared_input.prepare()
    sealed.assert_not_called()
    assert target.is_dir()
    if corruption == "manifest":
        assert damaged.read_bytes() == b"{}"
    elif corruption == "payload":
        assert damaged.read_bytes() == b"x" * len(prepared_input.content)
    else:
        assert damaged.is_symlink()


@pytest.mark.requires_root
@pytest.mark.parametrize("replay", [False, True])
def test_sealing_does_not_reopen_already_owned_files(
    prepared_input: PreparedInput, monkeypatch: pytest.MonkeyPatch, replay: bool,
) -> None:
    """封存使用当前复制或核验作用域的原句柄，不在验证后按路径重新取得另一份文件。"""
    from contextlib import contextmanager

    if replay:
        prepared_input.prepare()
    opened: list[Path] = []
    original = import_publication._open_source

    @contextmanager
    def read_source(path: Path, owner_uid: int, maximum: int) -> Iterator[io.BufferedReader]:
        opened.append(path)
        with original(path, owner_uid, maximum) as stream:
            yield stream

    monkeypatch.setattr(import_publication, "_open_source", read_source)
    assert prepared_input.prepare() == prepared_input.package.manifest_digest
    expected = [prepared_input.source / "manifest.json"]
    expected.extend(
        [prepared_input.target / "manifest.json", prepared_input.target / "document.pdf"]
        if replay else [prepared_input.source / "document.pdf"]
    )
    assert opened == expected
    assert (prepared_input.target / "document.pdf").read_bytes() == prepared_input.content
