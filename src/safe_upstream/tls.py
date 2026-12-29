"""专用上游 CA 信任锚校验与隔离 TLS 上下文构造。

本模块只接受单张、当前有效、自签且具备签发用途的 PEM 根 CA。运行时从稳定单链接文件描述符读取
材料，再通过 ``cadata`` 构造只包含该根的客户端上下文，避免修改系统 CA 或影响其他上游连接池。
"""

from __future__ import annotations

import os
import ssl
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization

_MAX_DEDICATED_CA_BYTES: Final[int] = 64 * 1024
_PEM_CERTIFICATE_BEGIN: Final[bytes] = b"-----BEGIN CERTIFICATE-----"
_PEM_CERTIFICATE_END: Final[bytes] = b"-----END CERTIFICATE-----"


class SafeUpstreamTlsConfigurationError(ValueError):
    """表示专用上游 TLS 信任锚未通过不泄漏路径或证书内容的配置校验。"""


def validate_dedicated_ca_pem(raw: bytes) -> x509.Certificate:
    """校验并返回一张可作为专用上游信任锚的 PEM 根 CA。

    参数:
        raw（bytes）表示有界读取的完整 PEM 文件内容。

    返回:
        x509.Certificate: 当前有效、自签且 ``CA=true``、``keyCertSign=true`` 的唯一证书。

    异常:
        SafeUpstreamTlsConfigurationError: 内容为空、含额外 PEM 块、不是根 CA、用途不符、过期或
            自签名校验失败时抛出；消息不包含证书正文、主题、指纹或文件路径。
    """

    if type(raw) is not bytes or not raw or len(raw) > _MAX_DEDICATED_CA_BYTES:
        raise SafeUpstreamTlsConfigurationError("专用上游 CA 文件大小非法")
    stripped = raw.strip()
    if (
        not stripped.startswith(_PEM_CERTIFICATE_BEGIN)
        or not stripped.endswith(_PEM_CERTIFICATE_END)
        or stripped.count(b"-----BEGIN ") != 1
        or stripped.count(b"-----END ") != 1
    ):
        raise SafeUpstreamTlsConfigurationError("专用上游 CA 必须只包含一张 PEM 证书")
    try:
        certificates = x509.load_pem_x509_certificates(stripped + b"\n")
    except ValueError as exc:
        raise SafeUpstreamTlsConfigurationError("专用上游 CA 证书无法解析") from exc
    if len(certificates) != 1:
        raise SafeUpstreamTlsConfigurationError("专用上游 CA 必须只包含一张 PEM 证书")
    certificate = certificates[0]
    try:
        basic_constraints = certificate.extensions.get_extension_for_class(
            x509.BasicConstraints
        )
        key_usage = certificate.extensions.get_extension_for_class(x509.KeyUsage)
    except x509.ExtensionNotFound as exc:
        raise SafeUpstreamTlsConfigurationError("专用上游 CA 缺少签发用途扩展") from exc
    if (
        not basic_constraints.critical
        or not basic_constraints.value.ca
        or not key_usage.critical
        or not key_usage.value.key_cert_sign
        or certificate.subject != certificate.issuer
    ):
        raise SafeUpstreamTlsConfigurationError("专用上游 CA 证书用途非法")
    now = datetime.now(UTC)
    if not certificate.not_valid_before_utc <= now < certificate.not_valid_after_utc:
        raise SafeUpstreamTlsConfigurationError("专用上游 CA 证书不在有效期内")
    try:
        certificate.verify_directly_issued_by(certificate)
    except (InvalidSignature, TypeError, ValueError) as exc:
        raise SafeUpstreamTlsConfigurationError("专用上游 CA 自签名校验失败") from exc
    return certificate


def build_dedicated_ca_ssl_context(certificate_file: str | Path) -> ssl.SSLContext:
    """从稳定单链接文件构造只信任该根 CA 的客户端 TLS 上下文。

    参数:
        certificate_file（str | Path）表示已经在组合根冻结的绝对本地文件路径。

    返回:
        ssl.SSLContext: 开启主机名校验、强制服务端证书并最低使用 TLS 1.2 的隔离上下文。

    异常:
        SafeUpstreamTlsConfigurationError: 路径、文件身份、读取、PEM 或 CA 语义不符合约束时抛出。
    """

    raw = _read_stable_ca_file(certificate_file)
    certificate = validate_dedicated_ca_pem(raw)
    canonical_pem = certificate.public_bytes(serialization.Encoding.PEM).decode("ascii")
    try:
        context = ssl.create_default_context(cadata=canonical_pem)
    except ssl.SSLError as exc:
        raise SafeUpstreamTlsConfigurationError("专用上游 CA 无法装入 TLS 上下文") from exc
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    return context


def _read_stable_ca_file(certificate_file: str | Path) -> bytes:
    """通过不跟随链接的文件描述符稳定读取一份有界 CA 材料。

    参数:
        certificate_file（str | Path）表示已经冻结的绝对 CA 文件路径。

    返回:
        bytes: 文件身份在读取前后保持一致且不超过固定上限的原始 PEM 内容。

    异常:
        SafeUpstreamTlsConfigurationError: 路径、文件类型、链接数、大小或稳定读取不符合约束时抛出。
    """

    if not isinstance(certificate_file, str | Path):
        raise SafeUpstreamTlsConfigurationError("专用上游 CA 路径类型非法")
    path = Path(certificate_file)
    if not path.is_absolute():
        raise SafeUpstreamTlsConfigurationError("专用上游 CA 路径必须是绝对路径")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    descriptor = -1
    try:
        path_metadata = path.lstat()
        if (
            not stat.S_ISREG(path_metadata.st_mode)
            or path_metadata.st_nlink != 1
            or not 0 < path_metadata.st_size <= _MAX_DEDICATED_CA_BYTES
        ):
            raise SafeUpstreamTlsConfigurationError("专用上游 CA 文件身份非法")
        descriptor = os.open(path, flags)
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or not 0 < before.st_size <= _MAX_DEDICATED_CA_BYTES
            or (before.st_dev, before.st_ino) != (path_metadata.st_dev, path_metadata.st_ino)
        ):
            raise SafeUpstreamTlsConfigurationError("专用上游 CA 文件身份非法")
        chunks: list[bytes] = []
        remaining = _MAX_DEDICATED_CA_BYTES + 1
        while remaining:
            chunk = os.read(descriptor, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        after = os.fstat(descriptor)
        before_identity = (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
        )
        after_identity = (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        )
        if before_identity != after_identity or len(raw) != before.st_size:
            raise SafeUpstreamTlsConfigurationError("专用上游 CA 文件读取期间发生变化")
        return raw
    except OSError as exc:
        raise SafeUpstreamTlsConfigurationError("专用上游 CA 文件不可安全读取") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
