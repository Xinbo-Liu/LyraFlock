"""验证不可变导入包的实际发布竞争、获胜身份核验、失败保留与清理；复用同一真实包 fixture。"""

from __future__ import annotations

import asyncio
import errno
import io
import os
import sys
from pathlib import Path

import pytest

from lyraflock_server import import_publication
from lyraflock_server.import_publication import ImportPreparationError
from tests import import_preparation_test_support as import_support
from tests.import_preparation_test_support import PreparedInput

prepared_input = import_support.prepared_input
pytestmark = [
    pytest.mark.requires_root,
    pytest.mark.skipif(sys.platform != "linux", reason="需要 Linux 的文件身份和目录同步语义"),
]


def test_concurrent_same_package_handoffs_adopt_one_published_identity(
    prepared_input: PreparedInput, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两个真实进程均在目标缺席时复制；发布竞争只形成一个包，两方返回相同身份。"""
    import multiprocessing
    from multiprocessing.connection import Connection

    context = multiprocessing.get_context("fork")
    ready = context.Barrier(2, timeout=5)
    original_rename = os.rename
    candidate_inode = 0

    def publish(source: Path, target: Path) -> None:
        nonlocal candidate_inode
        candidate_inode = (source / "document.pdf").stat().st_ino
        ready.wait()
        original_rename(source, target)

    def handoff(result: Connection) -> None:
        try:
            digest = prepared_input.prepare()
            result.send((digest, candidate_inode, (prepared_input.target / "document.pdf").stat().st_ino))
        except BaseException as error:
            result.send((type(error).__name__, str(error)))
        finally:
            result.close()

    monkeypatch.setattr(os, "rename", publish)
    readers = []
    processes = []
    try:
        for _ in range(2):
            reader, writer = context.Pipe(duplex=False)
            process = context.Process(target=handoff, args=(writer,))
            process.start()
            writer.close()
            readers.append(reader)
            processes.append(process)
        outcomes = []
        for reader in readers:
            assert reader.poll(10), "并发交接必须在有限时间内完成，不用固定等待代替交接屏障"
            outcomes.append(reader.recv())
        for process in processes:
            process.join(5)
            assert process.exitcode == 0
        assert [outcome[0] for outcome in outcomes] == [prepared_input.package.manifest_digest] * 2
        winner = (prepared_input.target / "document.pdf").stat().st_ino
        assert {outcome[2] for outcome in outcomes} == {winner}
        assert len({outcome[1] for outcome in outcomes}) == 2
        assert winner in {outcome[1] for outcome in outcomes}
        assert (prepared_input.target / "document.pdf").read_bytes() == prepared_input.content
        assert (prepared_input.target / "manifest.json").read_bytes() == prepared_input.package.manifest_canonical_bytes
        assert list((prepared_input.inbox / ".staging").iterdir()) == []
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
            process.join(5)
        for reader in readers:
            reader.close()


@pytest.mark.parametrize("collision_errno", [errno.EEXIST, errno.ENOTEMPTY], ids=errno.errorcode.get)
def test_publication_collision_uses_verified_winner_without_replacement(
    prepared_input: PreparedInput, monkeypatch: pytest.MonkeyPatch, collision_errno: int,
) -> None:
    """另一次真实交接先发布；不同平台的目录冲突码走同一核验，不覆盖获胜副本。"""
    original_rename = os.rename
    competing = False
    winners: list[int] = []

    def publish(source: Path, target: Path) -> None:
        nonlocal competing
        if not competing:
            competing = True
            assert prepared_input.prepare() == prepared_input.package.manifest_digest
            winners.append((target / "document.pdf").stat().st_ino)
            try:
                original_rename(source, target)
            except OSError as error:
                assert error.errno in {errno.EEXIST, errno.ENOTEMPTY}
                raise OSError(collision_errno, "publication_collision") from error
            pytest.fail("已有非空目录不能被第二次 rename 覆盖")
        original_rename(source, target)

    monkeypatch.setattr(os, "rename", publish)
    assert prepared_input.prepare() == prepared_input.package.manifest_digest
    assert winners == [(prepared_input.target / "document.pdf").stat().st_ino]
    assert (prepared_input.target / "document.pdf").read_bytes() == prepared_input.content
    assert (prepared_input.target / "manifest.json").read_bytes() == prepared_input.package.manifest_canonical_bytes
    assert list((prepared_input.inbox / ".staging").iterdir()) == []


@pytest.mark.parametrize("corruption,expected_error", [
    ("manifest", "upload_handoff_identity_conflict"),
    ("digest", "upload_handoff_target_digest_invalid"),
    ("size", "upload_handoff_target_size_invalid"),
    ("inventory", "upload_handoff_inventory_invalid"),
    pytest.param("symlink", errno.ELOOP, id="symlink-loop"),
    ("owner", "upload_handoff_target_invalid"),
])
def test_competing_invalid_package_is_not_adopted_or_modified(
    prepared_input: PreparedInput, monkeypatch: pytest.MonkeyPatch, corruption: str, expected_error: str | int,
) -> None:
    """冲突不能视为成功：核验获胜副本前不修权限，失败保留现场且清理自己的临时副本。"""
    original_rename = os.rename
    original_seal = import_publication._seal_prepared_directory
    competing = False
    sealed_winners: list[Path] = []
    observed: dict[str, tuple[int, int, bytes]] = {}

    def snapshot(target: Path) -> dict[str, tuple[int, int, bytes]]:
        return {
            path.name: (path.lstat().st_ino, path.lstat().st_mode, path.read_bytes())
            for path in target.iterdir()
        }

    def publish(source: Path, target: Path) -> None:
        nonlocal competing
        if not competing:
            competing = True
            prepared_input.prepare()
            if corruption == "manifest":
                (target / "manifest.json").write_bytes(b"{}")
            elif corruption == "digest":
                (target / "document.pdf").write_bytes(b"x" * len(prepared_input.content))
            elif corruption == "size":
                (target / "document.pdf").write_bytes(prepared_input.content[:-1])
            elif corruption == "inventory":
                (target / "extra.bin").write_bytes(b"unlisted")
            elif corruption == "symlink":
                (target / "document.pdf").unlink()
                (target / "document.pdf").symlink_to(prepared_input.source / "document.pdf")
            else:
                os.chown(target, 1, os.getgid())
            observed.update(snapshot(target))
        original_rename(source, target)

    def seal(
        target: Path,
        files: tuple[io.BufferedReader, io.BufferedReader],
        import_group_gid: int,
    ) -> None:
        if target == prepared_input.target:
            sealed_winners.append(target)
        original_seal(target, files, import_group_gid)

    monkeypatch.setattr(os, "rename", publish)
    monkeypatch.setattr(import_publication, "_seal_prepared_directory", seal)
    with pytest.raises(ImportPreparationError if isinstance(expected_error, str) else OSError) as captured:
        prepared_input.prepare()
    if isinstance(expected_error, str):
        assert str(captured.value) == expected_error
    else:
        assert isinstance(captured.value, OSError)
        assert captured.value.errno == expected_error
    assert competing and observed
    assert sealed_winners == []
    assert snapshot(prepared_input.target) == observed
    if corruption == "owner":
        assert prepared_input.target.stat().st_uid == 1
    assert list((prepared_input.inbox / ".staging").iterdir()) == []
    assert (prepared_input.source / "document.pdf").read_bytes() == prepared_input.content


@pytest.mark.parametrize("failure_errno", [errno.EACCES, errno.EIO, errno.ENOSPC], ids=errno.errorcode.get)
def test_noncollision_publication_error_is_not_masked_by_existing_identical_target(
    prepared_input: PreparedInput, monkeypatch: pytest.MonkeyPatch, failure_errno: int,
) -> None:
    """已经有同一内容也不能吞掉非目录冲突错误；当前调用仍失败，之后显式重放才能成功。"""
    original_rename = os.rename
    competing = False
    failure = OSError(failure_errno, "rename_failed")

    def publish(source: Path, target: Path) -> None:
        nonlocal competing
        if not competing:
            competing = True
            prepared_input.prepare()
            raise failure
        original_rename(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", publish)
        with pytest.raises(OSError) as captured:
            prepared_input.prepare()
        assert captured.value is failure
    winner = (prepared_input.target / "document.pdf").stat().st_ino
    assert list((prepared_input.inbox / ".staging").iterdir()) == []
    assert prepared_input.prepare() == prepared_input.package.manifest_digest
    assert (prepared_input.target / "document.pdf").stat().st_ino == winner


@pytest.mark.parametrize("boundary", ["seal", "inbox"])
@pytest.mark.parametrize("failure_kind", ["io", "deadline"])
def test_competing_winner_sync_failure_requires_explicit_successful_replay(
    prepared_input: PreparedInput, monkeypatch: pytest.MonkeyPatch, boundary: str, failure_kind: str,
) -> None:
    """获胜包核验后的同步仍可失败；失败不删除副本，重放补齐同步后才报告成功。"""
    original_rename, original_sync = os.rename, os.fsync
    competing = False
    winner_ready = False
    failure = (OSError("winner_sync_failed") if failure_kind == "io"
               else TimeoutError("upload_handoff_deadline_exhausted"))

    def publish(source: Path, target: Path) -> None:
        nonlocal competing, winner_ready
        if not competing:
            competing = True
            prepared_input.prepare()
            winner_ready = True
        original_rename(source, target)

    def sync(descriptor: int) -> None:
        path = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
        selected = (path == prepared_input.inbox if boundary == "inbox"
                    else path == prepared_input.target / "manifest.json")
        if winner_ready and selected:
            raise failure
        original_sync(descriptor)

    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", publish)
        patch.setattr(os, "fsync", sync)
        with pytest.raises(OSError) as captured:
            prepared_input.prepare()
        assert captured.value is failure
    winner = (prepared_input.target / "document.pdf").stat().st_ino
    assert (prepared_input.target / "document.pdf").read_bytes() == prepared_input.content
    assert list((prepared_input.inbox / ".staging").iterdir()) == []
    assert prepared_input.prepare() == prepared_input.package.manifest_digest
    assert (prepared_input.target / "document.pdf").stat().st_ino == winner


@pytest.mark.parametrize("change", ["metadata", "payload"])
def test_different_valid_package_winning_same_reference_is_rejected(
    prepared_input: PreparedInput, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    """同一包号不是身份相等；另一份完整合法清单先发布时，不接管、不改写其内容。"""
    import json
    from hashlib import sha256

    from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
    from knowledge_base.domain.import_processing.imports import ImmutableImportPackageV1

    original_rename = os.rename
    competing = False
    winner_raw: bytes | None = None
    winner_content = prepared_input.content
    winner_inode: int | None = None

    def publish(source: Path, target: Path) -> None:
        nonlocal competing, winner_raw, winner_content, winner_inode
        if not competing:
            competing = True
            document = json.loads(prepared_input.package.manifest_canonical_bytes)
            if change == "metadata":
                document["objects"][0]["citation_source_label"] = "另一份合法来源标签"
            else:
                winner_content = b"x" * len(prepared_input.content)
                document["objects"][0]["sha256"] = "sha256:" + sha256(winner_content).hexdigest()
                (prepared_input.source / "document.pdf").write_bytes(winner_content)
            del document["manifest_digest"]
            document["manifest_digest"] = "sha256:" + sha256(canonical_json_bytes_v1(document)).hexdigest()
            package = ImmutableImportPackageV1.from_canonical_bytes(canonical_json_bytes_v1(document))
            assert package.package_ref == prepared_input.package.package_ref
            assert package.manifest_digest != prepared_input.package.manifest_digest
            (prepared_input.source / "manifest.json").write_bytes(package.manifest_canonical_bytes)
            assert prepared_input.prepare(package=package) == package.manifest_digest
            winner_raw = package.manifest_canonical_bytes
            winner_inode = (target / "document.pdf").stat().st_ino
        original_rename(source, target)

    monkeypatch.setattr(os, "rename", publish)
    with pytest.raises(ImportPreparationError, match="^upload_handoff_identity_conflict$"):
        prepared_input.prepare()
    assert competing
    assert (prepared_input.target / "manifest.json").read_bytes() == winner_raw
    assert (prepared_input.target / "document.pdf").read_bytes() == winner_content
    assert (prepared_input.target / "document.pdf").stat().st_ino == winner_inode
    assert list((prepared_input.inbox / ".staging").iterdir()) == []


@pytest.mark.parametrize("media_type,suffix", [("text_pdf", "pdf"), ("docx", "docx"), ("xlsx", "xlsx")])
def test_real_upload_owner_and_import_group_keep_sealed_copy_isolated(
    prepared_input: PreparedInput, media_type: str, suffix: str,
) -> None:
    """使用真实不同 UID/GID 核验三种交接格式；不把 root 可读写当作部署权限通过。"""
    import json
    import multiprocessing
    import stat
    from hashlib import sha256
    from multiprocessing.connection import Connection

    from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
    from knowledge_base.domain.import_processing.imports import ImmutableImportPackageV1

    uploader_uid, uploader_gid = os.getuid() + 1, os.getgid() + 1
    reader_uid, reader_gid = uploader_uid + 1, uploader_gid + 1
    filename = f"document.{suffix}"
    document = json.loads(prepared_input.package.manifest_canonical_bytes)
    document["objects"][0].update(relative_path=filename, original_filename=f"资料.{suffix}", media_type=media_type)
    del document["manifest_digest"]
    document["manifest_digest"] = "sha256:" + sha256(canonical_json_bytes_v1(document)).hexdigest()
    package = ImmutableImportPackageV1.from_canonical_bytes(canonical_json_bytes_v1(document))
    (prepared_input.source / "document.pdf").unlink()
    (prepared_input.source / filename).write_bytes(prepared_input.content)
    (prepared_input.source / "manifest.json").write_bytes(package.manifest_canonical_bytes)
    for path in (prepared_input.source, *prepared_input.source.iterdir()):
        os.chown(path, uploader_uid, uploader_gid)

    def prepare() -> str:
        return asyncio.run(import_publication.prepare_import_directory(
            staging_root=prepared_input.staging, inbox_root=prepared_input.inbox,
            upload_ref=package.package_ref, upload_owner_uid=uploader_uid, import_group_gid=reader_gid,
            manifest_bytes=package.manifest_canonical_bytes, finalize=import_support.publication_finalizer,
        ))

    assert prepare() == package.manifest_digest
    target = prepared_input.target
    identities = {path.name: path.stat().st_ino for path in target.iterdir()}
    assert prepare() == package.manifest_digest
    assert target.stat().st_uid == 0 and target.stat().st_gid == reader_gid
    assert stat.S_IMODE(target.stat().st_mode) == 0o750
    for path in target.iterdir():
        assert path.stat().st_uid == 0 and path.stat().st_gid == reader_gid
        assert stat.S_IMODE(path.stat().st_mode) == 0o440

    # 已打开的目录 FD 排除 pytest 私有祖先目录干扰；实际 open 仍由内核检查包目录和文件权限。
    source_fd = os.open(prepared_input.source, os.O_RDONLY | os.O_DIRECTORY)
    target_fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY)

    def access(result: Connection, *, uploader: bool) -> None:
        try:
            os.setgroups([])
            os.setgid(uploader_gid if uploader else reader_gid)
            os.setuid(uploader_uid if uploader else reader_uid)
            if uploader:
                with pytest.raises(PermissionError):
                    os.open(filename, os.O_RDONLY, dir_fd=target_fd)
                descriptor = os.open(filename, os.O_WRONLY, dir_fd=source_fd)
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(b"changed")
            else:
                for name, expected in ((filename, prepared_input.content),
                                       ("manifest.json", package.manifest_canonical_bytes)):
                    descriptor = os.open(name, os.O_RDONLY, dir_fd=target_fd)
                    with os.fdopen(descriptor, "rb") as stream:
                        assert stream.read() == expected
                    with pytest.raises(PermissionError):
                        os.open(name, os.O_WRONLY, dir_fd=target_fd)
            result.send("verified")
        except BaseException as error:
            result.send((type(error).__name__, str(error)))
        finally:
            os.close(source_fd)
            os.close(target_fd)
            result.close()

    context = multiprocessing.get_context("fork")
    try:
        for uploader in (True, False):
            reader, writer = context.Pipe(duplex=False)
            process = context.Process(target=access, args=(writer,), kwargs={"uploader": uploader})
            try:
                process.start()
                writer.close()
                assert reader.poll(5), "真实权限检查必须在有限时间返回"
                assert reader.recv() == "verified"
                process.join(5)
                assert process.exitcode == 0
            finally:
                if process.is_alive():
                    process.terminate()
                if process.pid is not None:
                    process.join(5)
                reader.close()
                writer.close()
    finally:
        os.close(source_fd)
        os.close(target_fd)
    assert (prepared_input.source / filename).read_bytes() != prepared_input.content
    assert prepare() == package.manifest_digest
    assert (target / filename).read_bytes() == prepared_input.content
    assert (target / "manifest.json").read_bytes() == package.manifest_canonical_bytes
    assert {path.name: path.stat().st_ino for path in target.iterdir()} == identities
    assert list((prepared_input.inbox / ".staging").iterdir()) == []
