"""只读核验已转运 OCI layout 的唯一 linux/amd64 镜像闭包。"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import stat
from pathlib import Path

from agent_contracts.deployment.oci import (
    ContainerImageIdentityError,
    resolve_linux_amd64_oci_export_v1,
    verify_oci_manifest_v1,
)

_NOFOLLOW = int(getattr(os, "O_NOFOLLOW", 0))
_CLOEXEC = int(getattr(os, "O_CLOEXEC", 0))
_BINARY = int(getattr(os, "O_BINARY", 0))
_NONBLOCK = int(getattr(os, "O_NONBLOCK", 0))
_MAX_OCI_JSON_BYTES = 16 * 1024 * 1024


class OciExportVerificationError(RuntimeError):
    """离线 OCI 内容缺件、被替换或与选中平台身份不一致。"""


def _stable_identity(value: os.stat_result) -> tuple[int, int, int, int, int, int, int]:
    """核对文件在读取前后的设备、inode、权限和内容时间。"""

    return (
        value.st_dev, value.st_ino, value.st_mode, value.st_nlink,
        value.st_size, value.st_mtime_ns, value.st_ctime_ns,
    )


def _require_directory(path: Path) -> None:
    """拒绝缺失或被链接替换的 OCI 目录。"""

    try:
        info = path.lstat()
    except OSError as error:
        raise OciExportVerificationError("image_oci_directory_unavailable") from error
    if not stat.S_ISDIR(info.st_mode):
        raise OciExportVerificationError("image_oci_directory_invalid")


def _read_json_file(path: Path, *, code: str) -> bytes:
    """有界且无链接地读取索引或 manifest，读取期间变化则拒绝。"""

    try:
        before_path = path.lstat()
    except OSError as error:
        raise OciExportVerificationError(code + "_unavailable") from error
    if not stat.S_ISREG(before_path.st_mode) or before_path.st_nlink != 1:
        raise OciExportVerificationError(code + "_identity_invalid")
    try:
        descriptor = os.open(path, os.O_RDONLY | _NOFOLLOW | _CLOEXEC | _BINARY | _NONBLOCK)
    except OSError as error:
        raise OciExportVerificationError(code + "_unavailable") from error
    try:
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
            or not os.path.samestat(before, before_path)
            or not 0 < before.st_size <= _MAX_OCI_JSON_BYTES
        ):
            raise OciExportVerificationError(code + "_identity_invalid")
        chunks: list[bytes] = []
        remaining = before.st_size
        while remaining:
            chunk = os.read(descriptor, min(65_536, remaining))
            if not chunk:
                raise OciExportVerificationError(code + "_truncated")
            chunks.append(chunk)
            remaining -= len(chunk)
        if os.read(descriptor, 1):
            raise OciExportVerificationError(code + "_grew")
        after = os.fstat(descriptor)
        try:
            rebound = path.lstat()
        except OSError as error:
            raise OciExportVerificationError(code + "_changed") from error
        if _stable_identity(before) != _stable_identity(after) or not os.path.samestat(before, rebound):
            raise OciExportVerificationError(code + "_changed")
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _verify_payload_blob(*, blob_root: Path, digest: str, size: int) -> None:
    """定长流式核验 config/layer，拒绝链接、缺件和读取期间的文件替换。"""

    path = blob_root / digest.removeprefix("sha256:")
    try:
        before_path = path.lstat()
    except OSError as error:
        raise OciExportVerificationError("image_oci_blob_unavailable") from error
    if not stat.S_ISREG(before_path.st_mode) or before_path.st_nlink != 1:
        raise OciExportVerificationError("image_oci_blob_identity_invalid")
    try:
        descriptor = os.open(path, os.O_RDONLY | _NOFOLLOW | _CLOEXEC | _BINARY | _NONBLOCK)
    except OSError as error:
        raise OciExportVerificationError("image_oci_blob_unavailable") from error
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or not os.path.samestat(before, before_path):
            raise OciExportVerificationError("image_oci_blob_identity_invalid")
        if before.st_size != size:
            raise OciExportVerificationError("image_oci_blob_size_mismatch")
        actual = hashlib.sha256()
        remaining = size
        while remaining:
            chunk = os.read(descriptor, min(1_048_576, remaining))
            if not chunk:
                raise OciExportVerificationError("image_oci_blob_truncated")
            actual.update(chunk)
            remaining -= len(chunk)
        if os.read(descriptor, 1):
            raise OciExportVerificationError("image_oci_blob_grew")
        after = os.fstat(descriptor)
        try:
            rebound = path.lstat()
        except OSError as error:
            raise OciExportVerificationError("image_oci_blob_changed") from error
        if _stable_identity(before) != _stable_identity(after) or not os.path.samestat(before, rebound):
            raise OciExportVerificationError("image_oci_blob_changed")
        if not hmac.compare_digest("sha256:" + actual.hexdigest(), digest):
            raise OciExportVerificationError("image_oci_blob_digest_mismatch")
    finally:
        os.close(descriptor)


def verify_linux_amd64_oci_export_files_v1(*, root: Path, expected_manifest_digest: str) -> str:
    """回读真实 index、manifest、config 和全部 layer 字节，返回选中索引摘要。"""

    _require_directory(root)
    outer = _read_json_file(root / "index.json", code="image_oci_index")
    blob_root = root / "blobs" / "sha256"

    def read_blob(digest: str, size: int) -> bytes:
        _require_directory(root / "blobs")
        _require_directory(blob_root)
        raw = _read_json_file(blob_root / digest.removeprefix("sha256:"), code="image_oci_blob")
        if len(raw) != size:
            raise OciExportVerificationError("image_oci_blob_size_mismatch")
        return raw

    try:
        lock, _, manifest_size = resolve_linux_amd64_oci_export_v1(outer, read_index_blob=read_blob)
        if lock.linux_amd64_manifest_digest != expected_manifest_digest:
            raise OciExportVerificationError("image_oci_manifest_inspect_mismatch")
        manifest = read_blob(lock.linux_amd64_manifest_digest, manifest_size)
        verify_oci_manifest_v1(lock, manifest)
        # 共享解析器已限定描述符类型、尺寸上界及重复层摘要的一致性。
        document = json.loads(manifest)
        verified: set[str] = set()
        for descriptor in (document["config"], *document["layers"]):
            digest, size = descriptor["digest"], descriptor["size"]
            if digest not in verified:
                _verify_payload_blob(blob_root=blob_root, digest=digest, size=size)
                verified.add(digest)
    except ContainerImageIdentityError as error:
        raise OciExportVerificationError(f"image_oci_{error.code.value}") from error
    return lock.oci_index_digest


__all__ = ["OciExportVerificationError", "verify_linux_amd64_oci_export_files_v1"]
