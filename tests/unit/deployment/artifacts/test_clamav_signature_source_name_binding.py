"""通过真实目录换绑验证 ClamAV 快照始终对应固定来源路径而非已移走的旧目录。"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_contracts.deployment.clamav import CLAMAV_SIGNATURE_MEMBER_NAMES_V1
from knowledge_base.adapters.document_processing import _clamav_signature_source as signature_source

pytestmark = pytest.mark.skipif(os.name != "posix", reason="目录句柄与符号链接需要 POSIX")


def _root_owner_view(value: os.stat_result) -> SimpleNamespace:
    """仅归一测试 owner，保留真实内核 inode、权限、链接、容量和纳秒时钟。"""

    return SimpleNamespace(
        st_dev=value.st_dev,
        st_ino=value.st_ino,
        st_mode=value.st_mode,
        st_nlink=value.st_nlink,
        st_uid=0,
        st_gid=0,
        st_size=value.st_size,
        st_mtime_ns=value.st_mtime_ns,
        st_ctime_ns=value.st_ctime_ns,
    )


def _prepare_source(root: Path) -> None:
    """建立真实三成员目录，不修改宿主固定路径或要求 root 权限。"""

    root.mkdir(mode=0o755)
    for name in CLAMAV_SIGNATURE_MEMBER_NAMES_V1:
        member = root / name
        member.write_bytes(b"signature")
        member.chmod(0o444)


def _bind_filesystem_view(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    *,
    stage: str,
    mutate: Callable[[], None],
) -> tuple[list[int], list[int]]:
    """只替换 owner 视图并在指定系统调用后执行真实换绑，不全局修改 os。"""

    opened: list[int] = []
    closed: list[int] = []
    list_calls = 0
    last_member_stats = 0

    def open_file(path: str | Path, flags: int, *, dir_fd: int | None = None) -> int:
        """记录由真实内核安装的描述符以核对释放责任。"""

        descriptor = os.open(path, flags, dir_fd=dir_fd)
        opened.append(descriptor)
        return descriptor

    def close_file(descriptor: int) -> None:
        """实际关闭每个取得的描述符并登记关闭顺序。"""

        os.close(descriptor)
        closed.append(descriptor)

    def list_directory(descriptor: int) -> list[str]:
        """在首次或末次列举后替换目录名字，旧句柄仍指向旧目录。"""

        nonlocal list_calls
        names = os.listdir(descriptor)
        list_calls += 1
        if (stage == "first_list" and list_calls == 1) or (stage == "second_list" and list_calls == 2):
            mutate()
        return names

    def stat_name(
        path: str | Path,
        *,
        dir_fd: int | None = None,
        follow_symlinks: bool = True,
    ) -> SimpleNamespace:
        """在最后一个成员复核后换绑，覆盖接近快照返回的竞争窗口。"""

        nonlocal last_member_stats
        value = os.stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        if dir_fd is not None and path == CLAMAV_SIGNATURE_MEMBER_NAMES_V1[-1]:
            last_member_stats += 1
            if stage == "last_member" and last_member_stats == 2:
                mutate()
        return _root_owner_view(value)

    view = SimpleNamespace(
        **{
            **vars(os),
            "open": open_file,
            "close": close_file,
            "listdir": list_directory,
            "stat": stat_name,
            "fstat": lambda descriptor: _root_owner_view(os.fstat(descriptor)),
        }
    )
    monkeypatch.setattr(signature_source, "os", view)
    monkeypatch.setattr(signature_source, "CLAMAV_SIGNATURE_SOURCE_PATH_V1", root)
    return opened, closed


@pytest.mark.parametrize("operation", ("observe", "recheck"))
@pytest.mark.parametrize("stage", ("first_list", "second_list", "last_member"))
@pytest.mark.parametrize("replacement_kind", ("directory", "symlink", "missing"))
def test_observation_and_recheck_reject_rebound_directory_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    stage: str,
    replacement_kind: str,
) -> None:
    """固定名字不再指向原目录时，即使旧目录所有成员稳定也必须拒绝。"""

    root = tmp_path / "source"
    replacement = tmp_path / "replacement"
    retired = tmp_path / "retired"
    _prepare_source(root)
    _prepare_source(replacement)
    _bind_filesystem_view(monkeypatch, root, stage="never", mutate=lambda: None)
    expected = signature_source.observe_clamav_signature_source_v1()

    def rebind() -> None:
        """实际移走源目录，并分别改为另一目录、符号链接或缺失名字。"""

        root.rename(retired)
        if replacement_kind == "directory":
            replacement.rename(root)
        elif replacement_kind == "symlink":
            root.symlink_to(retired, target_is_directory=True)

    opened, closed = _bind_filesystem_view(monkeypatch, root, stage=stage, mutate=rebind)

    with pytest.raises(OSError):
        if operation == "observe":
            signature_source.observe_clamav_signature_source_v1()
        else:
            signature_source.require_clamav_signature_source_unchanged_v1(expected)

    assert sorted(opened) == sorted(closed)
    assert len(opened) == 4
    assert closed[-1] == opened[0]


def test_stable_directory_name_preserves_snapshot_and_releases_handles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实固定来源的正常观察与重复复核仍成功，并关闭全部目录与成员句柄。"""

    root = tmp_path / "source"
    _prepare_source(root)
    opened, closed = _bind_filesystem_view(monkeypatch, root, stage="never", mutate=lambda: None)

    snapshot = signature_source.observe_clamav_signature_source_v1()
    signature_source.require_clamav_signature_source_unchanged_v1(snapshot)

    assert all(info.st_size == len(b"signature") for _, info in snapshot.files)
    assert sorted(opened) == sorted(closed)
    assert len(opened) == 8


def test_installation_record_binds_image_candidate_and_only_sealed_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一组摘要只对已验的只读文件和候选镜像成立，文件身份变化使凭据失效。"""
    root = tmp_path / "source"
    _prepare_source(root)
    _bind_filesystem_view(monkeypatch, root, stage="never", mutate=lambda: None)
    digests = dict.fromkeys(CLAMAV_SIGNATURE_MEMBER_NAMES_V1, "sha256:" + "a" * 64)
    candidate, scanner = "sha256:" + "b" * 64, "sha256:" + "c" * 64
    with pytest.raises(ValueError, match="sealed ClamAV"):
        signature_source.observe_clamav_signature_source_v1().verification_record(candidate, scanner, digests)
    root.chmod(0o555)
    try:
        snapshot = signature_source.observe_clamav_signature_source_v1()
        record = snapshot.verification_record(candidate, scanner, digests)
        assert snapshot.verification_record(scanner, candidate, digests) != record
        daily = root / "daily.cvd"
        daily.chmod(0o644)
        with pytest.raises(ValueError, match="sealed ClamAV"):
            signature_source.observe_clamav_signature_source_v1().verification_record(candidate, scanner, digests)
        # 同一内核时钟刻度内的两次 chmod 可能具有相同的 ctime。显式改变同一文件的
        # mtime，并逐项检查两个时间字段，确保权限恢复后仍能区分这两次观察。
        before = daily.stat()
        os.utime(daily, ns=(before.st_atime_ns, before.st_mtime_ns + 2_000_000_000))
        daily.chmod(0o444)
        current = signature_source.observe_clamav_signature_source_v1()
        after = daily.stat()
        assert before.st_ino == after.st_ino and before.st_mtime_ns != after.st_mtime_ns
        updated = current.verification_record(candidate, scanner, digests)
        assert updated != record
        files = updated["files"]
        assert isinstance(files, dict)
        assert files["daily.cvd"][2:4] == [str(after.st_ctime_ns), str(after.st_mtime_ns)]
    finally:
        root.chmod(0o755)
