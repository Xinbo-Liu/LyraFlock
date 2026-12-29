"""用真实文件与祖先目录验证绑定记录读取不依赖无关兄弟项，且不放宽目标身份。"""

from __future__ import annotations

import os
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from knowledge_base.adapters.filesystem import backend_binding_files as binding_files

pytestmark = [
    pytest.mark.integration,
    pytest.mark.platform_linux,
    pytest.mark.requires_root,
    pytest.mark.skipif(
        sys.platform != "linux" or os.geteuid() != 0,
        reason="需要真实 Linux root 所有的完整祖先链与文件",
    ),
]


@pytest.fixture
def record() -> Iterator[tuple[Path, int]]:
    """在 root 家目录准备受信任来源，保留创建句柄供读期间变更正文；对外权限固定为 0440。"""
    import pwd

    with tempfile.TemporaryDirectory(
        prefix="lyraflock-kb-directory-", dir=pwd.getpwuid(os.geteuid()).pw_dir
    ) as temporary:
        target = Path(temporary) / "records" / "binding.json"
        target.parent.mkdir()
        with target.open("w+b", buffering=0) as writer:
            writer.write(b'{"revision":1}')
            os.fchmod(writer.fileno(), 0o440)
            yield target, writer.fileno()


def _read_during_mutation(
    target: Path, monkeypatch: pytest.MonkeyPatch, mutation: Callable[[], None],
) -> tuple[bytes, os.stat_result]:
    """在真实叶句柄打开后、第一次读取前触发变更；无论结果均核对读取器释放全部句柄。"""
    original_read = os.read
    changed = False

    def mutate_then_read(descriptor: int, size: int) -> bytes:
        nonlocal changed
        if not changed:
            changed = True
            mutation()
        return original_read(descriptor, size)

    before = set(os.listdir("/proc/self/fd"))
    monkeypatch.setattr(os, "read", mutate_then_read)
    try:
        return binding_files.read_backend_binding_file_v1(target, mode=0o440, maximum=64)
    finally:
        assert changed
        assert set(os.listdir("/proc/self/fd")) == before


@pytest.mark.parametrize("level", ["parent", "ancestor"])
@pytest.mark.parametrize(
    "change", ["create-file", "delete-file", "rename-file", "create-directory", "delete-directory"],
)
def test_unrelated_sibling_changes_do_not_invalidate_record(
    record: tuple[Path, int], monkeypatch: pytest.MonkeyPatch, level: str, change: str,
) -> None:
    """记录及授权目录身份未变时，其他文件发布、删除与子目录增减不应使同一记录读取失败。"""
    target, _ = record
    directory = target.parent if level == "parent" else target.parent.parent
    sibling = directory / "unrelated"
    if change in {"delete-file", "rename-file"}:
        sibling.write_bytes(b"other record")
    elif change == "delete-directory":
        sibling.mkdir()
    original = target.stat()
    parent = target.parent.stat()
    metadata = binding_files.backend_binding_metadata_v1((target,))

    def change_sibling() -> None:
        if change == "create-file":
            sibling.write_bytes(b"other record")
        elif change == "delete-file":
            sibling.unlink()
        elif change == "rename-file":
            sibling.rename(directory / "published")
        elif change == "create-directory":
            sibling.mkdir()
        else:
            sibling.rmdir()

    payload, observed_parent = _read_during_mutation(target, monkeypatch, change_sibling)
    assert payload == b'{"revision":1}'
    assert os.path.samestat(parent, observed_parent)
    assert os.path.samestat(original, target.stat())
    assert metadata == binding_files.backend_binding_metadata_v1((target,))


@pytest.mark.parametrize("level", ["parent", "ancestor"])
@pytest.mark.parametrize("change", ["permissions", "owner", "group", "replace", "symlink"])
def test_directory_authority_or_name_changes_are_still_rejected(
    record: tuple[Path, int], monkeypatch: pytest.MonkeyPatch, level: str, change: str,
) -> None:
    """目录变更必须拒绝；所有权反例仅改变快照字段，其他反例使用真实文件系统变更。"""
    target, _ = record
    directory = target.parent if level == "parent" else target.parent.parent
    moved = directory.with_name(directory.name + "-moved")

    def change_directory() -> None:
        if change == "permissions":
            directory.chmod(0o777)
        elif change in {"owner", "group"}:
            selected = directory.stat()
            original_fstat = os.fstat

            def observed_ownership(descriptor: int) -> os.stat_result:
                observed = original_fstat(descriptor)
                if os.path.samestat(observed, selected):
                    fields = list(observed)
                    fields[4 if change == "owner" else 5] = 10001
                    attributes = {
                        name: getattr(observed, name) for name in dir(observed) if name.startswith("st_")
                    }
                    return os.stat_result(fields, attributes)
                return observed

            monkeypatch.setattr(os, "fstat", observed_ownership)
        else:
            directory.rename(moved)
            if change == "replace":
                directory.mkdir()
            else:
                directory.symlink_to(moved, target_is_directory=True)

    try:
        with pytest.raises(ValueError, match="^query verification directory changed$"):
            _read_during_mutation(target, monkeypatch, change_directory)
    finally:
        if moved.exists():
            if directory.is_symlink():
                directory.unlink()
            else:
                directory.rmdir()
            moved.rename(directory)
        directory.chmod(0o700)


@pytest.mark.parametrize("change", ["replace", "rewrite", "truncate", "permissions", "hardlink", "symlink"])
def test_target_file_changes_are_still_rejected(
    record: tuple[Path, int], monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    """正文仍比较完整稳定快照；同长度改写、权限变化、替换与链接均不得借目录解耦而放行。"""
    target, writer = record
    replacement = target.with_name("replacement")
    replacement.write_bytes(target.read_bytes())
    replacement.chmod(0o440)

    def change_record() -> None:
        if change == "replace":
            replacement.replace(target)
        elif change in {"rewrite", "truncate"}:
            if change == "rewrite":
                os.pwrite(writer, b'{"revision":2}', 0)
                # 某些 Linux 文件系统在同一时钟 tick 内复用时间戳；明确改变 mtime，避免依赖 sleep。
                observed = target.stat()
                os.utime(target, ns=(observed.st_atime_ns, observed.st_mtime_ns + 1_000_000_000))
            else:
                os.ftruncate(writer, 0)
        elif change == "permissions":
            target.chmod(0o660)
        elif change == "hardlink":
            os.link(target, target.with_name("linked"))
        else:
            target.unlink()
            target.symlink_to(replacement)

    with pytest.raises(ValueError, match="^query verification file changed$"):
        _read_during_mutation(target, monkeypatch, change_record)


@pytest.mark.parametrize("boundary", ["file", "directory"])
def test_mount_identity_change_is_still_rejected(
    record: tuple[Path, int], monkeypatch: pytest.MonkeyPatch, boundary: str,
) -> None:
    """只对挂载观察值注入变化；仍用真实文件与目录句柄确认挂载检查没有被身份投影替代。"""
    target, _ = record
    original_mount = binding_files._mount
    selected = target.stat() if boundary == "file" else target.parent.stat()
    changed = False

    def observed_mount(descriptor: int) -> int:
        observed = original_mount(descriptor)
        return observed + 1 if changed and os.path.samestat(selected, os.fstat(descriptor)) else observed

    def change_mount_observation() -> None:
        nonlocal changed
        changed = True

    monkeypatch.setattr(binding_files, "_mount", observed_mount)
    with pytest.raises(ValueError, match=f"^query verification {boundary} changed$"):
        _read_during_mutation(target, monkeypatch, change_mount_observation)
