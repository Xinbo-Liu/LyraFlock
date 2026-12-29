"""PostgreSQL 备份的密钥、峰值容量、原始字节和异常后明文清理不变量。

备份身份与完整性由原生 PostgreSQL 物理清单验证，
PG 结构、治理高水位与物理工具验证由 test_postgres_backup 和发布集覆盖。
"""

import base64
import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from app.infrastructure.storage import keys
from app.infrastructure.storage.errors import StorageBackupConfigurationError
from app.infrastructure.storage.postgres_backup import archive, service
from app.infrastructure.storage.postgres_backup.contracts import PostgresBackupError

_KEY = b"k" * 32


class _BackupAbort(BaseException):
    """模拟写入已发生后的进程级中断，不被普通 Exception 捕获吞掉。"""


def test_backup_key_material_is_stable_and_strict() -> None:
    """保留历史原始密钥与标准 Base64；错误类型和长度不得宽松解码。"""
    assert keys.decode_backup_key_material(_KEY) == _KEY
    assert keys.decode_backup_key_material(base64.b64encode(_KEY) + b"\n") == _KEY
    # 负向类型测试：读取层要求原始字节，字符串不能冒充密钥材料。
    for invalid in (cast(bytes, "not-bytes"), b"not-base64!", base64.b64encode(b"short")):
        with pytest.raises(StorageBackupConfigurationError):
            keys.decode_backup_key_material(invalid)


def test_capacity_uses_actual_target_and_peak_reserve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """容量等于峰值加保留量可通过，差一字节即阻断，不探测其他卷。"""
    observed: list[Path] = []
    available = 1024 + service._RESERVE

    def usage(path: Path) -> SimpleNamespace:
        observed.append(path)
        return SimpleNamespace(free=available)

    monkeypatch.setattr(shutil, "disk_usage", usage)
    service._capacity(tmp_path, 1024)
    available -= 1
    with pytest.raises(PostgresBackupError, match="capacity_insufficient"):
        service._capacity(tmp_path, 1024)
    assert observed == [tmp_path, tmp_path]


@pytest.mark.parametrize("phase", ["encrypt", "decrypt"])
def test_sync_failure_cleans_only_owned_unpublished_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str,
) -> None:
    """文件内容写入后同步中断必须传播，并清理本次拥有的未发布密文或明文。"""
    source, encrypted, restored = tmp_path / "source", tmp_path / "encrypted", tmp_path / "restored"
    source.write_bytes(b"preserved raw archive" * 1024)
    if phase == "decrypt":
        archive.encrypt_archive(source, encrypted, _KEY, created_at_us=1)
    original = source.read_bytes()

    def abort(_descriptor: int) -> None:
        raise _BackupAbort

    monkeypatch.setattr(os, "fsync", abort)
    with pytest.raises(_BackupAbort):
        if phase == "encrypt":
            archive.encrypt_archive(source, encrypted, _KEY, created_at_us=1)
        else:
            archive.decrypt_archive(encrypted, restored, _KEY, 128 * 1024)
    assert source.read_bytes() == original
    assert not restored.exists() and not encrypted.with_name("encrypted.partial").exists()
    assert encrypted.exists() is (phase == "decrypt")


def test_source_change_before_encrypted_publication_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """加密期间源归档变化不能生成已验证备份，原目标不产生成功制品。"""
    source, target = tmp_path / "source", tmp_path / "target"
    source.write_bytes(b"frozen archive bytes")
    fsync = os.fsync
    changed = False

    def sync_then_change(descriptor: int) -> None:
        nonlocal changed
        fsync(descriptor)
        if not changed:
            changed = True
            source.write_bytes(b"changed archive bytes")

    monkeypatch.setattr(os, "fsync", sync_then_change)
    with pytest.raises(PostgresBackupError, match="^postgres_backup_file_changed$"):
        archive.encrypt_archive(source, target, _KEY, created_at_us=1)
    assert not target.exists() and not target.with_name("target.partial").exists()


def test_backup_plaintext_budget_is_enforced_before_encryption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """超出格式认证预算时不创建密文；不能只把 I/O 分块当成独立 GCM 消息。"""
    source, target = tmp_path / "source", tmp_path / "target"
    source.write_bytes(b"12345")
    monkeypatch.setattr(archive, "MAXIMUM_GCM_PLAINTEXT_BYTES", 4)
    with pytest.raises(PostgresBackupError, match="gcm_plaintext_limit"):
        archive.encrypt_archive(source, target, _KEY, created_at_us=1)
    assert set(tmp_path.iterdir()) == {source}
