"""目录项耐久化原语的平台与描述符生命周期测试。"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from host_filesystem import durability, managed_file, model_projection
from host_filesystem.file_identity import read_exact_regular_file_v1
from scripts.common import native_configuration


def test_fsync_directory_is_a_noop_without_posix_directory_handles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows 分支不得尝试打开目录或伪造不可移植的刷盘语义。"""

    def unexpected_open(*_args: object, **_kwargs: object) -> int:
        """一旦非 POSIX 分支触碰文件系统就让测试失败。"""

        raise AssertionError("non-POSIX directory fsync must be a no-op")

    monkeypatch.setattr(
        durability,
        "os",
        SimpleNamespace(name="nt", open=unexpected_open),
    )

    durability.fsync_directory(Path("C:/controlled"))


def test_fsync_directory_uses_nofollow_descriptor_and_closes_after_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POSIX 同步失败仍须关闭以禁止跟随链接打开的唯一目录描述符。"""

    directory = Path("/controlled")
    events: list[tuple[str, object]] = []

    def open_directory(path: Path, flags: int) -> int:
        """记录低层 owner 使用的目录与打开标志。"""

        events.append(("open", (path, flags)))
        return 41

    def fail_sync(descriptor: int) -> None:
        """在描述符已打开后注入目录刷盘失败。"""

        events.append(("fsync", descriptor))
        raise OSError("synthetic directory fsync failure")

    def close_directory(descriptor: int) -> None:
        """记录异常路径释放的目录描述符。"""

        events.append(("close", descriptor))

    monkeypatch.setattr(
        durability,
        "os",
        SimpleNamespace(
            name="posix",
            O_RDONLY=1,
            O_DIRECTORY=2,
            O_NOFOLLOW=4,
            open=open_directory,
            fsync=fail_sync,
            close=close_directory,
        ),
    )

    with pytest.raises(OSError, match="synthetic directory fsync failure"):
        durability.fsync_directory(directory)

    assert events == [
        ("open", (directory, 7)),
        ("fsync", 41),
        ("close", 41),
    ]


@pytest.mark.skipif(os.name != "posix", reason="需要 POSIX 目录同步")
@pytest.mark.parametrize("writer", ("managed", "native", "restore"))
def test_identical_managed_write_retries_failed_directory_sync_without_replacing_inode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writer: str,
) -> None:
    """替换已可见但目录同步失败时，相同正文须重新确认持久性才能放行后续动作。"""
    from deploy.control_plane import configuration_transaction as transaction

    path = tmp_path / "publish.json"
    if writer != "native":
        path.write_bytes(b'{"phase":"applying"}')
        path.chmod(0o600)
    raw = b'{"phase":"restoring"}'
    original_lstat = Path.lstat
    original_fsync = os.fsync
    parents = set(path.parents)

    def trusted_parent(location: Path) -> os.stat_result:
        # 父目录信任不是本用例断言目标；文件、inode、替换和最终目录同步使用真实系统调用。
        info = original_lstat(location)
        if location not in parents:
            return info
        fields = list(info)
        fields[stat.ST_UID] = 0
        fields[stat.ST_MODE] = info.st_mode & ~0o022
        return os.stat_result(fields)

    def unavailable_directory_sync(descriptor: int) -> None:
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError("directory sync unavailable")
        original_fsync(descriptor)

    def publish() -> None:
        if writer == "native":
            native_configuration.install_native_products([(path, raw, 0o600, os.getuid(), os.getgid())])
        elif writer == "restore":
            transaction.restore_files({path: 0o600}, {str(path): raw.decode()})
        else:
            managed_file.replace_file(path, raw, 0o600, uid=os.getuid(), gid=os.getgid())

    monkeypatch.setattr(transaction, "read_exact_regular_file_v1", lambda path, **options: read_exact_regular_file_v1(
        path, **{**options, "owner_uid": os.getuid(), "owner_gid": os.getgid()}))
    monkeypatch.setattr(transaction, "replace_file", lambda path, raw, mode: managed_file.replace_file(
        path, raw, mode, uid=os.getuid(), gid=os.getgid()))
    monkeypatch.setattr(Path, "lstat", trusted_parent)
    monkeypatch.setattr(os, "fsync", unavailable_directory_sync)
    with pytest.raises(OSError, match="directory sync unavailable"):
        publish()
    assert path.read_bytes() == raw
    inode = path.stat().st_ino
    with pytest.raises(OSError, match="directory sync unavailable"):
        publish()
    assert path.stat().st_ino == inode
    monkeypatch.setattr(os, "fsync", original_fsync)
    publish()
    assert path.read_bytes() == raw and path.stat().st_ino == inode
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.skipif(os.name != "posix", reason="需要 POSIX 目录同步")
@pytest.mark.parametrize("writer", ("projection", "restore"))
def test_projection_withdrawal_retries_directory_sync_after_marker_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writer: str,
) -> None:
    """删除已可见但目录同步失败时，重复撤销仍须确认持久性；未建目录保持不变。"""
    from deploy.control_plane import configuration_transaction as transaction

    plugin = tmp_path / "plugins.json"
    catalog = tmp_path / "model-catalog.json"
    marker = tmp_path / "model-generation.json"
    plugin.write_bytes(b"independent plugin configuration")
    catalog.write_bytes(b"model catalog")
    marker.write_bytes(b"selected generation")
    # root 文件身份不属于本用例断言目标；读取、删除及目录同步仍使用真实文件。
    monkeypatch.setattr(model_projection, "read_model_projection", lambda path, **_: path.read_bytes())
    monkeypatch.setattr(transaction, "read_exact_regular_file_v1", lambda path, **_: path.read_bytes())
    original_fsync = os.fsync
    directory = tmp_path.stat()
    attempts = 0
    unavailable = True

    def sync_directory(descriptor: int) -> None:
        nonlocal attempts
        info = os.fstat(descriptor)
        if (info.st_dev, info.st_ino) == (directory.st_dev, directory.st_ino):
            attempts += 1
            if unavailable:
                raise OSError("projection directory sync unavailable")
        original_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", sync_directory)
    def withdraw(plugin: Path) -> None:
        if writer == "projection":
            model_projection.withdraw_model_projection(plugin)
        else:
            path = plugin.with_name(marker.name)
            transaction.restore_files({path: 0o444}, {str(path): None})

    missing_plugin = tmp_path / "absent" / "plugins.json"
    withdraw(missing_plugin)
    assert not missing_plugin.parent.exists() and attempts == 0
    with pytest.raises(OSError, match="projection directory sync unavailable"):
        withdraw(plugin)
    assert not marker.exists()
    with pytest.raises(OSError, match="projection directory sync unavailable"):
        withdraw(plugin)
    assert attempts == 2
    unavailable = False
    withdraw(plugin)
    assert attempts == 3 and not marker.exists()
    assert plugin.read_bytes() == b"independent plugin configuration" and catalog.read_bytes() == b"model catalog"
