"""PG 加密备份发布碰撞及提交结果未知时保留既有制品，恢复不覆盖目标。"""

from pathlib import Path

import pytest

from app.filesystem.atomic_publish import AtomicFilePublishError, publish_file_no_replace
from app.infrastructure.storage.postgres_backup import archive

_KEY = b"k" * 32


class _PublishAbort(BaseException):
    """发布效果已发生但回执丢失的控制流异常。"""


def test_backup_publish_collision_preserves_competing_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """加密结束后出现竞争密文时禁止覆盖，也不把外部目标当成本次失败残片删除。"""
    source, target = tmp_path / "source", tmp_path / "backup"
    source.write_bytes(b"archive payload")

    def collide(_partial: Path, destination: Path) -> None:
        destination.write_bytes(b"competing backup")
        raise AtomicFilePublishError("collision")

    monkeypatch.setattr(archive, "publish_file_no_replace", collide)
    with pytest.raises(AtomicFilePublishError):
        archive.encrypt_archive(source, target, _KEY, created_at_us=1)
    assert target.read_bytes() == b"competing backup"
    assert not target.with_name("backup.partial").exists()


def test_backup_unknown_publication_keeps_authenticated_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """原子发布成功后中断不删除已发布密文；可用独立认证读取核对原始内容。"""
    source, target, restored = tmp_path / "source", tmp_path / "backup", tmp_path / "restored"
    source.write_bytes(b"archive payload")
    publish = publish_file_no_replace

    def publish_then_abort(partial: Path, destination: Path) -> None:
        publish(partial, destination)
        raise _PublishAbort

    monkeypatch.setattr(archive, "publish_file_no_replace", publish_then_abort)
    with pytest.raises(_PublishAbort):
        archive.encrypt_archive(source, target, _KEY, created_at_us=1)
    assert target.is_file() and not target.with_name("backup.partial").exists()
    archive.decrypt_archive(target, restored, _KEY, 4096)
    assert restored.read_bytes() == source.read_bytes()


def test_restore_collision_preserves_existing_plaintext(tmp_path: Path) -> None:
    """恢复排他创建失败时不能覆盖或清理调用前已有目标。"""
    source, encrypted, restored = tmp_path / "source", tmp_path / "backup", tmp_path / "restored"
    source.write_bytes(b"archive payload")
    archive.encrypt_archive(source, encrypted, _KEY, created_at_us=1)
    restored.write_bytes(b"competing restore")
    with pytest.raises(FileExistsError):
        archive.decrypt_archive(encrypted, restored, _KEY, 4096)
    assert restored.read_bytes() == b"competing restore"
