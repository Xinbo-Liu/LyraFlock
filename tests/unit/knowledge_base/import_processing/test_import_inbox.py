"""验证固定资料导入箱的 POSIX 句柄、树身份和流式读取边界。"""

from __future__ import annotations

import copy
import os
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.filesystem import import_inbox
from knowledge_base.adapters.filesystem.import_inbox import (
    ImportInboxFilesystemError,
    PosixImportInbox,
)
from knowledge_base.domain.import_processing.imports import ImmutableImportPackageV1

_POSIX_ONLY = pytest.mark.skipif(os.name != "posix", reason="需要 POSIX openat/O_NOFOLLOW/pread")
_UUID7_TIMESTAMP = 0x018F0A123456


def _uuid7(sequence: int) -> str:
    """生成固定且规范的 UUIDv7 测试身份。"""

    value = (_UUID7_TIMESTAMP << 80) | (0x7 << 76) | ((sequence & 0xFFF) << 64)
    value |= (0b10 << 62) | sequence
    return str(uuid.UUID(int=value))


def _digest_without(value: Mapping[str, object], field_name: str) -> str:
    """计算排除自身摘要字段后的规范 SHA-256。"""

    digest_document = copy.deepcopy(dict(value))
    digest_document.pop(field_name, None)
    return "sha256:" + sha256(canonical_json_bytes_v1(digest_document)).hexdigest()


def _build_manifest(
    *,
    package_ref: str,
    space_ref: str,
    relative_path: str,
    object_size: int,
    object_digest: str,
) -> bytes:
    """构造仅含一个来源文件的合法规范清单。"""

    basis_ref = _uuid7(10)
    declaration_ref = _uuid7(11)
    source_ref = _uuid7(12)
    source_version_ref = _uuid7(13)
    lineage_ref = _uuid7(14)
    acl_ref = _uuid7(15)
    selector: dict[str, list[str]] = {
        "department_refs": [],
        "position_refs": [],
        "user_account_refs": [],
    }
    acl: dict[str, object] = {
        "acl_policy_ref": acl_ref,
        "allow": selector,
        "canonical_digest": "sha256:" + "0" * 64,
        "deny": selector,
        "effective_at": "2026-01-01T00:00:00.000000Z",
        "expires_at": "2027-01-01T00:00:00.000000Z",
        "policy_kind": "space_authenticated",
        "policy_version": 1,
        "required_scope_refs": [],
        "space_ref": space_ref,
    }
    acl["canonical_digest"] = _digest_without(acl, "canonical_digest")
    document: dict[str, object] = {
        "acl_policies": [acl],
        "lineage_declarations": [
            {
                "effective_at": "2026-02-01T00:00:00.000000Z",
                "previous_source_version_ref": None,
                "relation_kind": "initial",
                "schema_version": "kb.source-lineage/1",
                "source_lineage_ref": lineage_ref,
                "source_version_ref": source_version_ref,
                "space_ref": space_ref,
            }
        ],
        "manifest_digest": "sha256:" + "0" * 64,
        "objects": [
            {
                "acl_policy_digest": acl["canonical_digest"],
                "acl_policy_ref": acl_ref,
                "acl_policy_version": 1,
                "business_effective_at": None,
                "business_timezone": "Asia/Shanghai",
                "citation_as_of_visibility": "business_date",
                "citation_source_label": "安全测试来源",
                "original_filename": None,
                "citation_version_label": "2026-08",
                "classification_ref": "public",
                "media_type": "text_pdf",
                "relative_path": relative_path,
                "rights_basis_ref": basis_ref,
                "sha256": object_digest,
                "size_bytes": object_size,
                "source_lineage_ref": lineage_ref,
                "source_object_ref": _uuid7(16),
                "source_ref": source_ref,
                "source_version_ref": source_version_ref,
            }
        ],
        "package_ref": package_ref,
        "produced_at": "2026-08-30T08:00:00.000000Z",
        "producer_ref": "system:filesystem-test",
        "producer_identity_source": "workbench",
        "rights_bases": [
            {
                "basis_kind": "owner_permission",
                "basis_ref": basis_ref,
                "evidence_digest": "sha256:" + "1" * 64,
                "evidence_location": "artifact:test-permission",
                "permitted_use": ["general_assistance"],
                "provider_ref": "provider:test",
                "redistribution_mode": "organization_only",
                "schema_version": "kb.source-rights-basis/1",
                "valid_from": "2026-01-01T00:00:00.000000Z",
                "valid_until": "2027-01-01T00:00:00.000000Z",
            }
        ],
        "rights_declarations": [
            {
                "basis_ref": basis_ref,
                "content_owner_ref": "owner:test",
                "declaration_ref": declaration_ref,
                "permitted_use": "general_assistance",
                "rights_expires_at": "2026-12-31T00:00:00.000000Z",
                "schema_version": "kb.source-rights-declaration/1",
                "source_ref": source_ref,
                "source_version_ref": source_version_ref,
                "space_ref": space_ref,
            }
        ],
        "schema_version": 1,
        "space_ref": space_ref,
    }
    document["manifest_digest"] = _digest_without(document, "manifest_digest")
    return canonical_json_bytes_v1(document)


def _write_package(
    root: Path,
    *,
    data: bytes = b"%PDF-1.7\nsecure fixture\n",
) -> tuple[ImmutableImportPackageV1, Path, Path]:
    """把合法单文件包写入临时固定根并返回领域对象与路径。"""

    package_ref = _uuid7(1)
    space_ref = _uuid7(2)
    relative_path = "documents/source.pdf"
    digest = "sha256:" + sha256(data).hexdigest()
    manifest = _build_manifest(
        package_ref=package_ref,
        space_ref=space_ref,
        relative_path=relative_path,
        object_size=len(data),
        object_digest=digest,
    )
    package_directory = root / package_ref
    object_path = package_directory / relative_path
    object_path.parent.mkdir(parents=True)
    object_path.write_bytes(data)
    (package_directory / "manifest.json").write_bytes(manifest)
    return ImmutableImportPackageV1.from_canonical_bytes(manifest), package_directory, object_path


@contextmanager
def _open_fixture(
    root: Path,
    package: ImmutableImportPackageV1,
) -> Iterator[Any]:
    """显式把临时根交给测试实例，不改写生产默认根。"""

    with PosixImportInbox(root=root).open_unique_package(
        space_ref=package.space_ref,
        manifest_digest=package.manifest_digest,
    ) as handle:
        yield handle


def test_sparse_identity_rejects_zero_or_insufficient_allocated_blocks() -> None:
    """非空文件即使 st_blocks 为零也不能绕过稀疏文件拒绝。"""

    identity = import_inbox._FileIdentityV1(
        device=1,
        inode=2,
        mode=0o100400,
        owner_uid=1,
        owner_gid=1,
        link_count=1,
        size_bytes=4097,
        modified_ns=1,
        changed_ns=1,
        allocated_blocks=0,
    )
    with pytest.raises(ImportInboxFilesystemError, match="import_sparse_file_forbidden"):
        import_inbox._require_not_sparse(identity, field_name="fixture")

    fully_allocated = replace(identity, allocated_blocks=9)
    import_inbox._require_not_sparse(fully_allocated, field_name="fixture")


def test_manifest_size_limit_is_checked_before_first_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """清单超过固定上限时必须在稳定描述符首次读取和内容分配前失败。"""

    stat_result: Any = type(
        "StatResult",
        (),
        {
            "st_dev": 1,
            "st_ino": 2,
            "st_mode": 0o100400,
            "st_uid": 3,
            "st_gid": 4,
            "st_nlink": 1,
            "st_size": 16_777_217,
            "st_mtime_ns": 5,
            "st_ctime_ns": 6,
            "st_blocks": 32769,
        },
    )()
    closed: list[int] = []
    monkeypatch.setattr(os, "stat", lambda *_args, **_kwargs: stat_result)
    monkeypatch.setattr(os, "open", lambda *_args, **_kwargs: 73)
    monkeypatch.setattr(os, "fstat", lambda _descriptor: stat_result)
    monkeypatch.setattr(os, "close", closed.append)

    def reject_pread(*_args: object) -> bytes:
        pytest.fail("超限清单不得进入 pread")

    monkeypatch.setattr(os, "pread", reject_pread, raising=False)
    with pytest.raises(
        ImportInboxFilesystemError,
        match="import_manifest_size_limit_exceeded",
    ):
        import_inbox._read_stable_manifest(11)
    assert closed == [73]


def test_directory_names_reject_control_and_surrogateescape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """目录项必须可严格编码为 UTF-8 且不含控制字符。"""

    for bad_name in ("line\nbreak", "bad\udcffname"):
        monkeypatch.setattr(os, "listdir", lambda _descriptor, value=bad_name: [value])
        with pytest.raises(ImportInboxFilesystemError, match="import_directory_name_invalid"):
            import_inbox._list_directory_names(123, field_name="fixture")


@_POSIX_ONLY
def test_happy_path_streams_bytes_and_closes_all_descriptors(
    tmp_path: Path,
) -> None:
    """只读正式包而跳过私有半成品；退出对象和包上下文后描述符均失效。"""

    root = tmp_path / "inbox"
    root.mkdir()
    staging = root / ".staging"
    staging.mkdir(mode=0o700)
    (staging / "unfinished-manifest.json").write_text("incomplete", encoding="utf-8")
    package, _package_directory, _object_path = _write_package(root)
    handle: Any
    reader: Any
    with _open_fixture(root, package) as handle:
        with handle.open_object(package.objects[0]) as reader:
            descriptor = reader.descriptor
            assert b"".join(reader.iter_chunks(chunk_size=7)) == b"%PDF-1.7\nsecure fixture\n"
            os.fstat(descriptor)
        with pytest.raises(ImportInboxFilesystemError, match="import_object_handle_closed"):
            _ = reader.descriptor
    with pytest.raises(ImportInboxFilesystemError, match="import_package_handle_closed"):
        handle.verify_tree_unchanged()
    with pytest.raises(OSError):
        os.fstat(descriptor)
    staging.chmod(0o755)
    with (
        pytest.raises(ImportInboxFilesystemError, match="import_staging_directory_invalid"),
        _open_fixture(root, package),
    ):
        pytest.fail("不能跳过权限异常的暂存目录")


@pytest.mark.parametrize(
    "mutation",
    ("symlink", "manifest-symlink", "hardlink", "fifo", "extra-file"),
)
@_POSIX_ONLY
def test_package_inventory_rejects_untrusted_file_shapes(
    mutation: str,
    tmp_path: Path,
) -> None:
    """链接、特殊文件和未登记文件均不能成为合法包树。"""

    root = tmp_path / "inbox"
    root.mkdir()
    package, package_directory, object_path = _write_package(root)
    if mutation == "symlink":
        object_path.unlink()
        object_path.symlink_to(tmp_path / "outside.pdf")
    elif mutation == "manifest-symlink":
        manifest_path = package_directory / "manifest.json"
        outside_manifest = tmp_path / "outside-manifest.json"
        outside_manifest.write_bytes(manifest_path.read_bytes())
        manifest_path.unlink()
        manifest_path.symlink_to(outside_manifest)
    elif mutation == "hardlink":
        os.link(object_path, tmp_path / "outside-hardlink.pdf")
    elif mutation == "fifo":
        object_path.unlink()
        os.mkfifo(object_path)
    else:
        (package_directory / "unexpected.bin").write_bytes(b"extra")

    with (
        pytest.raises(ImportInboxFilesystemError),
        PosixImportInbox(root=root).open_unique_package(
            space_ref=package.space_ref,
            manifest_digest=package.manifest_digest,
        ),
    ):
        pytest.fail("不可信包树不得进入上下文")


@_POSIX_ONLY
def test_object_open_keeps_nofollow_and_nonblocking_for_raced_fifo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """对象在 lstat 后换成 FIFO 时仍以非阻塞方式打开并拒绝，不会挂住处理进程。"""

    if not Path("/proc/self/fd").is_dir():
        pytest.skip("当前 POSIX 环境不提供 /proc/self/fd")
    package_directory = tmp_path / "package"
    package_directory.mkdir()
    fifo_path = package_directory / "source.pdf"
    os.mkfifo(fifo_path)
    donor = tmp_path / "donor.pdf"
    donor.write_bytes(b"regular")
    donor_stat = donor.stat()
    package_descriptor = os.open(package_directory, os.O_RDONLY | os.O_DIRECTORY)
    original_stat = os.stat
    original_open = os.open
    before = len(os.listdir("/proc/self/fd"))

    def fake_stat(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes] | int,
        *,
        dir_fd: int | None = None,
        follow_symlinks: bool = True,
    ) -> os.stat_result:
        if (
            path == "source.pdf"
            and dir_fd is not None
            and os.path.samestat(os.fstat(dir_fd), os.fstat(package_descriptor))
        ):
            return donor_stat
        return original_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

    def checked_open(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        if (
            path == "source.pdf"
            and dir_fd is not None
            and os.path.samestat(os.fstat(dir_fd), os.fstat(package_descriptor))
        ):
            assert flags & os.O_NOFOLLOW
            assert flags & os.O_NONBLOCK
        return original_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "stat", fake_stat)
    monkeypatch.setattr(os, "open", checked_open)
    try:
        with pytest.raises(ImportInboxFilesystemError, match="import_object_open_identity_mismatch"):
            import_inbox._open_relative_regular_file(package_descriptor, "source.pdf")
    finally:
        os.close(package_descriptor)
    assert len(os.listdir("/proc/self/fd")) == before - 1


@_POSIX_ONLY
def test_child_directory_fstat_failure_closes_new_descriptor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """子目录已打开后 fstat 失败时，新描述符不能遗留在进程中。"""

    if not Path("/proc/self/fd").is_dir():
        pytest.skip("当前 POSIX 环境不提供 /proc/self/fd")
    parent = tmp_path / "parent"
    (parent / "child").mkdir(parents=True)
    parent_descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    original_fstat = os.fstat

    def fail_child_fstat(descriptor: int) -> os.stat_result:
        if descriptor != parent_descriptor:
            raise OSError("injected fstat failure")
        return original_fstat(descriptor)

    before = len(os.listdir("/proc/self/fd"))
    monkeypatch.setattr(os, "fstat", fail_child_fstat)
    try:
        with pytest.raises(ImportInboxFilesystemError, match="import_directory_open_failed"):
            import_inbox._open_child_directory(parent_descriptor, "child")
    finally:
        monkeypatch.setattr(os, "fstat", original_fstat)
        os.close(parent_descriptor)
    assert len(os.listdir("/proc/self/fd")) == before - 1


@pytest.mark.parametrize("mismatch", ("size", "digest"))
@_POSIX_ONLY
def test_object_reader_rejects_declared_size_or_digest_mismatch(
    mismatch: str,
    tmp_path: Path,
) -> None:
    """对象的实际大小和完整 SHA-256 必须同时等于清单。"""

    root = tmp_path / "inbox"
    root.mkdir()
    package, _package_directory, object_path = _write_package(root)
    if mismatch == "size":
        object_path.write_bytes(object_path.read_bytes() + b"x")
        error_code = "import_object_size_mismatch"
    else:
        original = object_path.read_bytes()
        object_path.write_bytes(b"X" + original[1:])
        error_code = "import_object_digest_mismatch"
    with (
        _open_fixture(root, package) as handle,
        pytest.raises(ImportInboxFilesystemError, match=error_code),
        handle.open_object(package.objects[0]),
    ):
        pytest.fail("身份不一致的对象不得进入上下文")


@_POSIX_ONLY
def test_object_change_during_read_is_detected_on_context_exit(
    tmp_path: Path,
) -> None:
    """对象打开后即使保持相同长度，退出上下文时也必须发现身份变化。"""

    root = tmp_path / "inbox"
    root.mkdir()
    package, _package_directory, object_path = _write_package(root)
    with (
        _open_fixture(root, package) as handle,
        pytest.raises(ImportInboxFilesystemError, match="import_object_identity_changed"),
        handle.open_object(package.objects[0]) as reader,
    ):
        _ = tuple(reader.iter_chunks())
        content = object_path.read_bytes()
        object_path.write_bytes(b"X" + content[1:])


@_POSIX_ONLY
def test_sparse_object_is_rejected_before_hashing(
    tmp_path: Path,
) -> None:
    """目录清点阶段拒绝物理块不足的稀疏对象。"""

    root = tmp_path / "inbox"
    root.mkdir()
    package_ref = _uuid7(1)
    space_ref = _uuid7(2)
    package_directory = root / package_ref
    object_path = package_directory / "documents/source.pdf"
    object_path.parent.mkdir(parents=True)
    with object_path.open("wb") as stream:
        stream.seek(1_048_576)
        stream.write(b"x")
    if object_path.stat().st_blocks * 512 >= object_path.stat().st_size:
        pytest.skip("当前文件系统不报告稀疏物理块")
    manifest = _build_manifest(
        package_ref=package_ref,
        space_ref=space_ref,
        relative_path="documents/source.pdf",
        object_size=object_path.stat().st_size,
        object_digest="sha256:" + "2" * 64,
    )
    (package_directory / "manifest.json").write_bytes(manifest)
    package = ImmutableImportPackageV1.from_canonical_bytes(manifest)
    with (
        pytest.raises(ImportInboxFilesystemError, match="import_sparse_file_forbidden"),
        PosixImportInbox(root=root).open_unique_package(
            space_ref=package.space_ref,
            manifest_digest=package.manifest_digest,
        ),
    ):
        pytest.fail("稀疏对象不得进入上下文")


@_POSIX_ONLY
def test_duplicate_discovery_fails_ambiguous_without_descriptor_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一目录项被扫描快照重复交付时按多匹配失败且关闭全部句柄。"""

    root = tmp_path / "inbox"
    root.mkdir()
    package, _package_directory, _object_path = _write_package(root)
    root_inode = root.stat().st_ino
    original_list = import_inbox._list_directory_names

    def duplicate_root_entry(descriptor: int, *, field_name: str) -> list[str]:
        names = original_list(descriptor, field_name=field_name)
        if os.fstat(descriptor).st_ino == root_inode:
            return [*names, *names]
        return names

    monkeypatch.setattr(import_inbox, "_list_directory_names", duplicate_root_entry)
    if not Path("/proc/self/fd").is_dir():
        pytest.skip("当前 POSIX 环境不提供 /proc/self/fd")
    before = len(os.listdir("/proc/self/fd"))
    with (
        pytest.raises(ImportInboxFilesystemError, match="import_package_ambiguous"),
        PosixImportInbox(root=root).open_unique_package(
            space_ref=package.space_ref,
            manifest_digest=package.manifest_digest,
        ),
    ):
        pytest.fail("多匹配不得进入上下文")
    assert len(os.listdir("/proc/self/fd")) == before


@_POSIX_ONLY
def test_root_change_during_discovery_fails_before_yield(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """扫描快照形成后根目录新增条目时，唯一匹配结论不得继续使用。"""

    root = tmp_path / "inbox"
    root.mkdir()
    package, _package_directory, _object_path = _write_package(root)
    original_read = import_inbox._read_stable_manifest
    mutated = False

    def mutate_root_after_read(descriptor: int) -> bytes:
        nonlocal mutated
        result = original_read(descriptor)
        if not mutated:
            mutated = True
            (root / "late-entry").write_bytes(b"late")
        return result

    monkeypatch.setattr(import_inbox, "_read_stable_manifest", mutate_root_after_read)
    with (
        pytest.raises(ImportInboxFilesystemError, match="import_inbox_root_identity_changed"),
        PosixImportInbox(root=root).open_unique_package(
            space_ref=package.space_ref,
            manifest_digest=package.manifest_digest,
        ),
    ):
        pytest.fail("变化中的根目录不得形成唯一匹配结论")


@_POSIX_ONLY
def test_root_change_during_handle_construction_fails_before_yield(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首次根身份复核后若又出现目录变化，交付句柄前的最终复核仍会拒绝。"""

    root = tmp_path / "inbox"
    root.mkdir()
    package, _package_directory, _object_path = _write_package(root)
    original_read = import_inbox._read_stable_manifest
    read_calls = 0

    def mutate_root_on_second_read(descriptor: int) -> bytes:
        nonlocal read_calls
        result = original_read(descriptor)
        read_calls += 1
        if read_calls == 2:
            (root / "late-during-handle").write_bytes(b"late")
        return result

    monkeypatch.setattr(import_inbox, "_read_stable_manifest", mutate_root_on_second_read)
    with (
        pytest.raises(ImportInboxFilesystemError, match="import_inbox_root_identity_changed"),
        PosixImportInbox(root=root).open_unique_package(
            space_ref=package.space_ref,
            manifest_digest=package.manifest_digest,
        ),
    ):
        pytest.fail("句柄构造期间变化的根目录不得形成稳定匹配")


@_POSIX_ONLY
def test_manifest_change_between_discovery_and_inventory_fails_before_yield(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首次解析与包树清点之间清单被替换时，不得交付混合身份句柄。"""

    root = tmp_path / "inbox"
    root.mkdir()
    package, package_directory, _object_path = _write_package(root)
    manifest_path = package_directory / "manifest.json"
    original_inventory = import_inbox._inventory_package_tree
    mutated = False

    def mutate_after_inventory(
        package_descriptor: int,
        *,
        expected_object_paths: set[str],
    ) -> Mapping[str, object]:
        nonlocal mutated
        result = original_inventory(
            package_descriptor,
            expected_object_paths=expected_object_paths,
        )
        if not mutated:
            mutated = True
            raw = manifest_path.read_bytes()
            manifest_path.write_bytes(raw.replace(b"filesystem-test", b"filesystem-tesX", 1))
        return result

    monkeypatch.setattr(import_inbox, "_inventory_package_tree", mutate_after_inventory)
    with (
        pytest.raises(
            ImportInboxFilesystemError,
            match="import_package_manifest_changed_during_open",
        ),
        PosixImportInbox(root=root).open_unique_package(
            space_ref=package.space_ref,
            manifest_digest=package.manifest_digest,
        ),
    ):
        pytest.fail("清单混合身份不得进入上下文")


@_POSIX_ONLY
def test_same_manifest_bytes_rewrite_during_open_still_changes_tree_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """清单内容即使被改回相同字节，元数据身份变化也必须在交付句柄前失败。"""

    root = tmp_path / "inbox"
    root.mkdir()
    package, package_directory, _object_path = _write_package(root)
    manifest_path = package_directory / "manifest.json"
    original_inventory = import_inbox._inventory_package_tree
    inventory_calls = 0

    def rewrite_after_first_inventory(
        package_descriptor: int,
        *,
        expected_object_paths: set[str],
    ) -> Mapping[str, object]:
        nonlocal inventory_calls
        result = original_inventory(
            package_descriptor,
            expected_object_paths=expected_object_paths,
        )
        inventory_calls += 1
        if inventory_calls == 1:
            raw = manifest_path.read_bytes()
            manifest_path.write_bytes(raw)
            manifest_path.chmod(0o600)
        return result

    monkeypatch.setattr(import_inbox, "_inventory_package_tree", rewrite_after_first_inventory)
    with (
        pytest.raises(
            ImportInboxFilesystemError,
            match="import_package_tree_changed_during_open",
        ),
        PosixImportInbox(root=root).open_unique_package(
            space_ref=package.space_ref,
            manifest_digest=package.manifest_digest,
        ),
    ):
        pytest.fail("元数据身份变化的清单不得进入上下文")


@_POSIX_ONLY
def test_tree_change_after_open_is_detected(
    tmp_path: Path,
) -> None:
    """包打开后新增文件必须使最终树身份验证失败。"""

    root = tmp_path / "inbox"
    root.mkdir()
    package, package_directory, _object_path = _write_package(root)
    with _open_fixture(root, package) as handle:
        (package_directory / "late.bin").write_bytes(b"late")
        with pytest.raises(ImportInboxFilesystemError, match="import_package_unregistered_file"):
            handle.verify_tree_unchanged()


@_POSIX_ONLY
def test_symlinked_fixed_root_is_rejected(
    tmp_path: Path,
) -> None:
    """生产固定根若被替换为符号链接，O_NOFOLLOW 必须拒绝打开。"""

    target = tmp_path / "target"
    target.mkdir()
    root_link = tmp_path / "inbox-link"
    root_link.symlink_to(target, target_is_directory=True)
    with (
        pytest.raises(ImportInboxFilesystemError, match="import_inbox_root_unavailable"),
        PosixImportInbox(root=root_link).open_unique_package(
            space_ref=_uuid7(2),
            manifest_digest="sha256:" + "0" * 64,
        ),
    ):
        pytest.fail("符号链接根不得进入上下文")
