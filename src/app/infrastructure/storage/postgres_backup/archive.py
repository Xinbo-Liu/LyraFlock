"""全量备份的稳定文件清单、无链接归档和AES-256-GCM流式认证，不解释数据库格式。"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import stat
import struct
import tarfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from app.filesystem.atomic_publish import publish_file_no_replace
from app.infrastructure.storage.postgres_backup.contracts import PostgresBackupError
from host_filesystem.file_identity import same_file_snapshot_v1
from host_filesystem.path_safety import has_redirect_path_component

_HEADER = struct.Struct(">8s12sQQ32s")
_MAGIC = b"LYFKBKP1"
_CHUNK = 1024 * 1024
# NIST SP800-38D §5.2.1.1: 单次GCM明文不超过2^39-256位，不能把I/O分块误当独立nonce。
MAXIMUM_GCM_PLAINTEXT_BYTES = 2**36 - 32


def canonical(value: object) -> bytes:
    """证据采用确定性JSON编码，不接受NaN或重复键。"""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def private_directory(path: Path) -> Path:
    """只能使用已登记且当前职责独占的真实目录，不能替调用者创建外层资源。"""
    if not path.is_absolute() or has_redirect_path_component(path):
        raise PostgresBackupError("postgres_backup_directory_invalid")
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or os.name != "posix"
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise PostgresBackupError("postgres_backup_private_directory_required")
    return path


@contextmanager
def open_regular_file(path: Path) -> Iterator[BinaryIO]:
    """非阻塞打开单链接普通文件，读取完成后复核句柄与路径的稳定身份。"""
    if not path.is_absolute() or has_redirect_path_component(path):
        raise PostgresBackupError("postgres_backup_file_invalid")
    descriptor = os.open(
        path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0),
    )
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise PostgresBackupError("postgres_backup_file_invalid")
        stream = os.fdopen(descriptor, "rb")
        descriptor = -1
        with stream:
            yield stream
            if not same_file_snapshot_v1(before, os.fstat(stream.fileno())) or not same_file_snapshot_v1(
                before, path.lstat()
            ):
                raise PostgresBackupError("postgres_backup_file_changed")
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def digest_file(path: Path) -> tuple[str, int]:
    """在单一无跟随句柄上计算摘要，结束前复核路径、inode及内容时间身份。"""
    with open_regular_file(path) as stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(_CHUNK), b""):
            digest.update(chunk)
        return digest.hexdigest(), os.fstat(stream.fileno()).st_size


def tree_manifest(root: Path) -> list[dict[str, object]]:
    """穷举真实目录及单链接文件，链接和设备在复制前拒绝；空目录也进入证据。"""
    if not root.is_absolute() or has_redirect_path_component(root):
        raise PostgresBackupError("postgres_backup_tree_invalid")
    if not root.is_dir():
        raise PostgresBackupError("postgres_backup_tree_missing")
    result: list[dict[str, object]] = []
    for path in sorted(root.rglob("*")):
        if has_redirect_path_component(path):
            raise PostgresBackupError("postgres_backup_tree_redirected")
        info = path.lstat()
        name = path.relative_to(root).as_posix()
        if stat.S_ISDIR(info.st_mode):
            result.append({"path": name, "kind": "directory"})
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            digest, size = digest_file(path)
            result.append({"path": name, "kind": "file", "bytes": size, "sha256": digest})
        else:
            raise PostgresBackupError("postgres_backup_tree_special_file")
    return result


def copy_tree(source: Path, destination: Path) -> list[dict[str, object]]:
    """按冻结清单复制到排他新根，前后树必须相同；不跟随任何链接。"""
    before = tree_manifest(source)
    destination.mkdir(mode=0o700)
    destination.chmod(0o700)
    for row in before:
        source_path = source / str(row["path"])
        target = destination / str(row["path"])
        if row["kind"] == "directory":
            target.mkdir(mode=0o700)
            target.chmod(0o700)
        else:
            with open_regular_file(source_path) as incoming, exclusive_file(target) as outgoing:
                while chunk := incoming.read(_CHUNK):
                    outgoing.write(chunk)
                outgoing.flush()
                os.fsync(outgoing.fileno())
    if tree_manifest(source) != before or tree_manifest(destination) != before:
        raise PostgresBackupError("postgres_backup_file_copy_mismatch")
    return before


def exclusive_file(path: Path) -> BinaryIO:
    """在私有工作根内排他创建普通0600文件，不覆盖已有制品。"""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if os.name == "posix":
            os.fchmod(descriptor, 0o600)
        return os.fdopen(descriptor, "wb")
    except BaseException:
        os.close(descriptor)
        raise


def write_private(path: Path, content: bytes) -> None:
    """排他写入并同步一份私有证据。"""
    with exclusive_file(path) as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def create_archive(root: Path, target: Path, maximum_bytes: int) -> tuple[str, int]:
    """只把已闭合树作为普通文件/目录加入tar；不保留外部链接或宿主绝对路径。"""
    before = tree_manifest(root)
    with exclusive_file(target) as stream, tarfile.open(fileobj=stream, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for row in before:
            path = root / str(row["path"])
            info = archive.gettarinfo(str(path), arcname=str(row["path"]))
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.mode = 0o700 if info.isdir() else 0o600
            if info.isdir():
                archive.addfile(info)
            else:
                with open_regular_file(path) as content:
                    archive.addfile(info, content)
            if stream.tell() > maximum_bytes:
                raise PostgresBackupError("postgres_backup_plaintext_budget_exceeded")
    digest, size = digest_file(target)
    if size > maximum_bytes or tree_manifest(root) != before:
        raise PostgresBackupError("postgres_backup_archive_changed")
    return digest, size


def read_archive_manifest(source: Path, maximum_bytes: int) -> bytes:
    """从已认证的本地归档读取唯一清单，先核对版本和来源，再允许创建恢复目录。"""
    content: bytes | None = None
    with open_regular_file(source) as stream, tarfile.open(fileobj=stream, mode="r:") as archive:
        for member in archive:
            if member.name.removeprefix("./") != "manifest.json":
                continue
            if (content is not None or not member.isfile() or member.sparse is not None
                    or not 0 < member.size <= maximum_bytes):
                raise PostgresBackupError("postgres_backup_manifest_invalid")
            data = archive.extractfile(member)
            if data is None:
                raise PostgresBackupError("postgres_backup_manifest_invalid")
            with data:
                content = data.read(maximum_bytes + 1)
            if len(content) != member.size:
                raise PostgresBackupError("postgres_backup_manifest_invalid")
    if content is None:
        raise PostgresBackupError("postgres_backup_manifest_invalid")
    return content


def extract_archive(source: Path, target: Path, maximum_bytes: int, *, existing_empty_root: bool = False) -> None:
    """认证后的归档仍按闭集逐项提取，拒绝越界、重复、链接和膨胀文件。"""
    if existing_empty_root:
        private_directory(target)
        if any(target.iterdir()):
            raise PostgresBackupError("postgres_backup_archive_root_not_empty")
    else:
        target.mkdir(mode=0o700)
        target.chmod(0o700)
    names: set[str] = set()
    total = 0
    with open_regular_file(source) as stream, tarfile.open(fileobj=stream, mode="r:") as archive:
        for member in archive:
            # PostgreSQL 原生 tar 可以带 ./ 前缀及目录尾斜杠；只移除这些表示差异，绝不折叠 ..。
            raw_name = member.name.removeprefix("./")
            if member.isdir():
                raw_name = raw_name.rstrip("/")
            if raw_name in {"", "."} and member.isdir():
                continue
            name = PurePosixPath(raw_name)
            if (
                name.is_absolute()
                or not name.parts
                or any(part in {".", ".."} for part in name.parts)
                or "\\" in member.name
                or raw_name != name.as_posix()
                or raw_name in names
                or not (member.isfile() or member.isdir())
                or member.sparse is not None
            ):
                raise PostgresBackupError("postgres_backup_archive_member_invalid")
            names.add(raw_name)
            total += member.size
            if member.size < 0 or total > maximum_bytes:
                raise PostgresBackupError("postgres_backup_archive_budget_exceeded")
            destination = target.joinpath(*name.parts)
            if not destination.parent.is_dir() or has_redirect_path_component(destination):
                raise PostgresBackupError("postgres_backup_archive_parent_invalid")
            if member.isdir():
                destination.mkdir(mode=0o700)
                destination.chmod(0o700)
                continue
            incoming = archive.extractfile(member)
            if incoming is None:
                raise PostgresBackupError("postgres_backup_archive_member_invalid")
            written = 0
            with incoming, exclusive_file(destination) as output:
                while chunk := incoming.read(_CHUNK):
                    output.write(chunk)
                    written += len(chunk)
                output.flush()
                os.fsync(output.fileno())
            if written != member.size:
                raise PostgresBackupError("postgres_backup_archive_truncated")


def encrypt_archive(source: Path, target: Path, key: bytes, *, created_at_us: int) -> tuple[str, int]:
    """头、长度、时间和明文摘要共同进入GCM认证，临时密文同步后不覆盖发布。"""
    if len(key) != 32 or created_at_us < 0:
        raise PostgresBackupError("postgres_backup_crypto_parameters_invalid")
    digest, size = digest_file(source)
    if not 0 < size <= MAXIMUM_GCM_PLAINTEXT_BYTES:
        raise PostgresBackupError("postgres_backup_gcm_plaintext_limit")
    nonce = secrets.token_bytes(12)
    header = _HEADER.pack(_MAGIC, nonce, created_at_us, size, bytes.fromhex(digest))
    context = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
    context.authenticate_additional_data(header)
    partial = target.with_name(target.name + ".partial")
    created: tuple[int, int] | None = None
    try:
        with open_regular_file(source) as incoming, exclusive_file(partial) as output:
            info = os.fstat(output.fileno())
            created = info.st_dev, info.st_ino
            output.write(header)
            while chunk := incoming.read(_CHUNK):
                output.write(context.update(chunk))
            output.write(context.finalize())
            output.write(context.tag)
            output.flush()
            os.fsync(output.fileno())
        if digest_file(source) != (digest, size):
            raise PostgresBackupError("postgres_backup_archive_changed")
        publish_file_no_replace(partial, target)
        return digest, size
    finally:
        if created is not None and partial.exists():
            current = partial.lstat()
            if (current.st_dev, current.st_ino) == created:
                partial.unlink()


def decrypt_archive(
    source: Path, target: Path, key: bytes, maximum_bytes: int, *, expected_sha256: str | None = None,
) -> tuple[str, int, int]:
    """解密前核对调用方提供的密文摘要，认证标签和明文摘要均通过后才交付文件。"""
    if len(key) != 32:
        raise PostgresBackupError("postgres_backup_crypto_parameters_invalid")
    original_digest, encrypted_size = digest_file(source)
    if expected_sha256 is not None and original_digest != expected_sha256:
        raise PostgresBackupError("postgres_backup_ciphertext_receipt_mismatch")
    created: tuple[int, int] | None = None
    success = False
    try:
        with open_regular_file(source) as incoming:
            raw = incoming.read(_HEADER.size)
            if len(raw) != _HEADER.size:
                raise PostgresBackupError("postgres_backup_header_invalid")
            magic, nonce, created_at_us, size, expected = _HEADER.unpack(raw)
            if (
                magic != _MAGIC
                or not 0 < size <= min(maximum_bytes, MAXIMUM_GCM_PLAINTEXT_BYTES)
                or encrypted_size != _HEADER.size + size + 16
            ):
                raise PostgresBackupError("postgres_backup_header_invalid")
            context = Cipher(algorithms.AES(key), modes.GCM(nonce)).decryptor()
            context.authenticate_additional_data(raw)
            digest = hashlib.sha256()
            with exclusive_file(target) as output:
                info = os.fstat(output.fileno())
                created = info.st_dev, info.st_ino
                remaining = size
                while remaining:
                    chunk = incoming.read(min(_CHUNK, remaining))
                    if not chunk:
                        raise PostgresBackupError("postgres_backup_truncated")
                    remaining -= len(chunk)
                    plaintext = context.update(chunk)
                    output.write(plaintext)
                    digest.update(plaintext)
                try:
                    final = context.finalize_with_tag(incoming.read(16))
                except InvalidTag:
                    raise PostgresBackupError("postgres_backup_authentication_failed") from None
                if incoming.read(1):
                    raise PostgresBackupError("postgres_backup_trailing_data")
                output.write(final)
                digest.update(final)
                output.flush()
                os.fsync(output.fileno())
            if digest.digest() != expected or digest_file(source) != (original_digest, encrypted_size):
                raise PostgresBackupError("postgres_backup_content_mismatch")
        success = True
        return digest.hexdigest(), size, created_at_us
    finally:
        if not success and created is not None and target.exists():
            current = target.lstat()
            if (current.st_dev, current.st_ino) == created:
                target.unlink()
