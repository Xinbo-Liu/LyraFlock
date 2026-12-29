"""验证共用 POSIX 读取器的非阻塞准入、精确身份和失败后描述符释放。"""

from __future__ import annotations

import errno
import os
import subprocess
import sys
from pathlib import Path

import pytest

from host_filesystem import file_identity as file_identity

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.name != "posix", reason="需要 POSIX 文件身份和 FIFO"),
]


# 只在反例存在时触发进程超时，正确实现立即拒绝；不启动写端、不 sleep、不轮询。
_FIFO_READER = '''
import os
import runpy
import sys
from pathlib import Path

if sys.argv[4] != "exact":
    sys.path.insert(0, str(Path(sys.argv[1]).parents[1]))
if sys.argv[4] == "private":
    from app.filesystem.private_files import PrivateFileConfigurationError, read_private_bytes
    reader = read_private_bytes
    arguments = {"purpose": "FIFO test", "max_bytes": 8}
    error_type = PrivateFileConfigurationError
    expected_message = "FIFO test在读取期间发生变化"
elif sys.argv[4] == "purge":
    from app.infrastructure.storage.file_safety import delete_identity_bound_file, IdentityBoundDeleteDecision
    reader = delete_identity_bound_file
    arguments = {"inspect": lambda snapshot: IdentityBoundDeleteDecision.DELETE}
else:
    reader = runpy.run_path(sys.argv[1])["read_exact_regular_file_v1"]
    arguments = {"owner_uid": os.getuid(), "owner_gid": os.getgid(), "mode": 0o400, "maximum_bytes": 8}
    error_type = OSError
    expected_message = "file kind"
path = Path(sys.argv[2])
if sys.argv[3] == "replace":
    real_open = os.open
    def replace_before_open(value, flags):
        path.unlink()
        os.mkfifo(path, 0o400)
        return real_open(value, flags)
    os.open = replace_before_open
if sys.argv[4] == "purge":
    result = reader(path, **arguments)
    assert result.purged_count == 0 and result.blocked
    assert not tuple(path.parent.glob(".artifact-purge-*.quarantine"))
else:
    try:
        reader(path, **arguments)
    except error_type as error:
        assert str(error) == expected_message, str(error)
    else:
        raise AssertionError("FIFO accepted as a regular file")
'''


def _regular_file(tmp_path: Path, payload: bytes) -> Path:
    """建立归当前真实用户所有、权限精确为只读的普通文件。"""
    path = tmp_path / "record"
    path.write_bytes(payload)
    path.chmod(0o400)
    return path


def _read(path: Path, *, maximum_bytes: int = 8) -> bytes:
    """使用文件实际身份调用产品入口，不替换权限检查。"""
    info = path.stat()
    return file_identity.read_exact_regular_file_v1(
        path,
        owner_uid=info.st_uid,
        owner_gid=info.st_gid,
        mode=0o400,
        maximum_bytes=maximum_bytes,
    )


@pytest.mark.parametrize(
    ("reader_name", "replace_before_open"),
    [("exact", False), ("exact", True), ("private", True), ("purge", True)],
    ids=["existing-fifo", "replaced-at-open", "private-replaced-at-open", "purge-replaced-at-open"],
)
def test_fifo_is_rejected_without_waiting_for_writer(
    tmp_path: Path, reader_name: str, replace_before_open: bool,
) -> None:
    """真实 FIFO 的类型拒绝不依赖写者出现；子进程截止仅保护测试自身。"""
    path = tmp_path / "record"
    if replace_before_open:
        _regular_file(tmp_path, b"record")
    else:
        os.mkfifo(path, 0o400)
    subprocess.run(
        [sys.executable, "-c", _FIFO_READER, file_identity.__file__, str(path),
         "replace" if replace_before_open else "existing", reader_name],
        check=True,
        capture_output=True,
        timeout=3,
    )


@pytest.mark.parametrize("size", [1, 65_536, 65_537])
def test_exact_limit_and_multiple_chunks_remain_readable(tmp_path: Path, size: int) -> None:
    """非阻塞准入不改变普通文件的精确上限和跨块读取结果。"""
    payload = b"x" * size
    assert _read(_regular_file(tmp_path, payload), maximum_bytes=size) == payload


@pytest.mark.parametrize("payload", [b"", b"x" * 9], ids=["empty", "oversize"])
def test_size_contract_is_preserved(tmp_path: Path, payload: bytes) -> None:
    """普通文件仍必须非空且不超过调用方预算。"""
    with pytest.raises(OSError, match="^file size$"):
        _read(_regular_file(tmp_path, payload))


@pytest.mark.parametrize("kind", ["directory", "symlink", "hardlink"])
def test_non_regular_or_linked_paths_are_rejected(tmp_path: Path, kind: str) -> None:
    """禁止链接与非普通文件的既有责任不因打开标志变化而放宽。"""
    path = _regular_file(tmp_path, b"record")
    target = tmp_path / "target"
    if kind == "directory":
        path.unlink()
        path.mkdir()
    elif kind == "symlink":
        path.rename(target)
        path.symlink_to(target)
    else:
        os.link(path, target)
    with pytest.raises(OSError):
        _read(path)


@pytest.mark.parametrize("field", ["owner_uid", "owner_gid", "mode"])
def test_exact_ownership_and_mode_are_preserved(tmp_path: Path, field: str) -> None:
    """实际元数据与任一预期身份字段不一致时必须拒绝。"""
    path = _regular_file(tmp_path, b"record")
    info = path.stat()
    expected = {"owner_uid": info.st_uid, "owner_gid": info.st_gid, "mode": 0o400}
    expected[field] += 1
    with pytest.raises(OSError, match="^file identity$"):
        file_identity.read_exact_regular_file_v1(path, maximum_bytes=8, **expected)


@pytest.mark.parametrize("mutation", ["replace", "read-error"])
def test_failed_read_closes_owned_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str,
) -> None:
    """路径读中替换和底层读取错误都只能失败，并释放唯一拥有的文件句柄。"""
    path = _regular_file(tmp_path, b"record")
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"record")
    replacement.chmod(0o400)
    original_read = os.read
    descriptors: set[int] = set()

    def changed_read(descriptor: int, size: int) -> bytes:
        if descriptor not in descriptors:
            descriptors.add(descriptor)
            if mutation == "read-error":
                raise OSError(errno.EIO, "injected read failure")
            replacement.replace(path)
        return original_read(descriptor, size)

    monkeypatch.setattr(os, "read", changed_read)
    with pytest.raises(OSError):
        _read(path)
    assert len(descriptors) == 1
    for descriptor in descriptors:
        with pytest.raises(OSError) as closed:
            os.fstat(descriptor)
        assert closed.value.errno == errno.EBADF


@pytest.mark.parametrize("prefix_size", (0, 3, 65_536), ids=("empty", "partial", "missing-last-byte"))
def test_premature_eof_is_not_a_complete_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prefix_size: int,
) -> None:
    """真实文件元数据不变时，注入的提前 EOF 也必须拒绝，不能返回空字节或截断前缀。"""
    payload = b"x" * 65_537
    path = _regular_file(tmp_path, payload)
    identity = path.stat()
    original_read = os.read
    descriptors: set[int] = set()
    delivered = 0

    def premature_read(descriptor: int, size: int) -> bytes:
        """只注入读取层提前结束，权限、大小、前后元数据和关闭动作均使用真实文件系统。"""
        nonlocal delivered
        descriptors.add(descriptor)
        if delivered == prefix_size:
            return b""
        chunk = original_read(descriptor, min(size, prefix_size - delivered))
        delivered += len(chunk)
        return chunk

    monkeypatch.setattr(os, "read", premature_read)
    with pytest.raises(OSError, match="^file changed$"):
        _read(path, maximum_bytes=len(payload))
    assert delivered == prefix_size
    assert file_identity.same_file_snapshot_v1(identity, path.stat())
    assert path.read_bytes() == payload
    assert len(descriptors) == 1
    for descriptor in descriptors:
        with pytest.raises(OSError) as closed:
            os.fstat(descriptor)
        assert closed.value.errno == errno.EBADF


@pytest.mark.parametrize("chunk_size", (1, 3))
def test_short_chunks_are_accumulated_until_verified_eof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chunk_size: int,
) -> None:
    """单次读取不足请求长度不是提前 EOF；完整累积后仍返回未经修改的全部字节。"""
    payload = b"complete-source"
    path = _regular_file(tmp_path, payload)
    original_read = os.read

    def short_read(descriptor: int, size: int) -> bytes:
        """缩小每次真实系统读取，不生成模拟正文或改变文件大小。"""
        return original_read(descriptor, min(size, chunk_size))

    monkeypatch.setattr(os, "read", short_read)
    assert _read(path, maximum_bytes=len(payload)) == payload
