"""数据库备份与独立治理账本的受控 AES-256 密钥读取，不依赖数据库驱动。"""

import base64
from pathlib import Path

from app.filesystem.private_files import PrivateFileConfigurationError, read_private_bytes
from app.infrastructure.storage.errors import StorageBackupConfigurationError


def decode_backup_key_material(content: bytes) -> bytes:
    """接受原始 32 字节或严格标准 Base64，保持原加密材料可解密。"""
    if not isinstance(content, bytes):
        raise StorageBackupConfigurationError("备份密钥内容必须是 bytes")
    if len(content) == 32:
        return content
    try:
        decoded = base64.b64decode(content.strip(), validate=True)
    except ValueError:
        raise StorageBackupConfigurationError("备份密钥必须是 32 字节原始值或标准 Base64") from None
    if len(decoded) != 32:
        raise StorageBackupConfigurationError("备份密钥解码后必须恰好为 32 字节")
    return decoded


def load_backup_key(key_file: str | Path, *, expected_owner_uid: int | None = None) -> bytes:
    """只读取当前职责或 root 明确登记属主的私密密钥，拒绝链接和过宽权限。"""
    try:
        return decode_backup_key_material(read_private_bytes(
            key_file, purpose="备份密钥", max_bytes=4096, expected_owner_uid=expected_owner_uid,
        ))
    except PrivateFileConfigurationError:
        raise StorageBackupConfigurationError("备份密钥的文件身份或权限不符") from None
