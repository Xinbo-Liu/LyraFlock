"""在改变服务前核对 HTTPS 入口证书的 SAN、有效期与可信私钥配对。"""

from __future__ import annotations

import ipaddress
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization

from agent_contracts.observability.service_logs import caddy_certificate_log_digest
from host_filesystem.file_identity import read_exact_regular_file_v1
from host_filesystem.path_safety import has_redirect_path_component
from host_filesystem.trusted_posix_path import open_trusted_root_parent_v1, read_trusted_root_regular_v1


def installed_certificate_log_digest(pem: str) -> str:
    """按锁定 CertMagic 的顺序投影已由安装器验真的公开叶证书，只保留摘要。"""
    certificate = x509.load_pem_x509_certificate(pem.encode("ascii"))
    common_names = certificate.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)
    common_name = str(common_names[-1].value) if common_names else ""
    names = [common_name.lower()] if common_name else []
    san = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    for kind in (x509.DNSName, x509.IPAddress, x509.RFC822Name, x509.UniformResourceIdentifier):
        for value in san.get_values_for_type(kind):
            text = str(value.ipv4_mapped or value) if isinstance(value, ipaddress.IPv6Address) else str(value)
            if text != common_name:
                names.append(text if kind is x509.UniformResourceIdentifier else text.lower())
    return caddy_certificate_log_digest(names, int(certificate.not_valid_after_utc.timestamp()))


def verified_certificate_pem(path: Path, *, origins: tuple[str, ...], now: datetime | None = None) -> str:
    """只返回已核实 SAN 与有效期的证书公文字节，不读取私钥。"""
    if has_redirect_path_component(path):
        raise ValueError("HTTPS 证书路径不可包含重定向")
    raw = _read_root_certificate_input(path, maximum_bytes=65_536)
    return verified_certificate_pem_bytes_v1(raw, origins=origins, now=now)


def verified_certificate_pem_bytes_v1(
    raw: bytes, *, origins: tuple[str, ...], now: datetime | None = None,
) -> str:
    """核验一次已冻结证书字节的 SAN 与有效期；不重新打开路径。"""
    try:
        certificate = x509.load_pem_x509_certificate(raw)
        subject_names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        text = raw.decode("ascii")
    except (ValueError, x509.ExtensionNotFound):
        raise ValueError("HTTPS 证书缺少可核对的 SAN 或格式无效") from None
    observed = now or datetime.now(UTC)
    if not certificate.not_valid_before_utc <= observed < certificate.not_valid_after_utc:
        raise ValueError("HTTPS 证书当前不在有效期内")
    for origin in origins:
        host = urlsplit(origin).hostname
        if host is None:
            raise ValueError("HTTPS Origin 缺少主机名")
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            normalized = host.casefold()
            names = subject_names.get_values_for_type(x509.DNSName)
            matched = any(
                name.casefold() == normalized or (
                    name.startswith("*.") and normalized.endswith(name[1:].casefold())
                    and normalized.count(".") == name.count(".")
                )
                for name in names
            )
        else:
            matched = address in subject_names.get_values_for_type(x509.IPAddress)
        if not matched:
            raise ValueError("HTTPS 证书 SAN 未覆盖安装配置的入口主机")
    return text


def verified_private_key_pem(certificate_pem: str, private_key_path: Path) -> str:
    """从可信 root 父目录读取独占私钥，再核对已通过 SAN 检查的证书配对。"""
    try:
        raw = read_trusted_root_regular_v1(private_key_path, mode=0o600, maximum_bytes=65_536)
    except (OSError, ValueError) as error:
        raise ValueError("workbench_tls_private_key_invalid") from error
    return verified_private_key_pem_bytes_v1(certificate_pem, raw)


def verified_private_key_pem_bytes_v1(certificate_pem: str, raw: bytes) -> str:
    """核对已验证证书与私钥字节的公钥配对，返回原始 ASCII PEM。"""
    try:
        certificate_key = x509.load_pem_x509_certificate(certificate_pem.encode("ascii")).public_key()
        private_key = serialization.load_pem_private_key(raw, password=None)
        certificate_public = certificate_key.public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        private_public = private_key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    except (TypeError, ValueError, UnsupportedAlgorithm) as error:
        raise ValueError("workbench_tls_private_key_invalid") from error
    if certificate_public != private_public:
        raise ValueError("workbench_tls_key_mismatch")
    try:
        return raw.decode("ascii")
    except UnicodeDecodeError as error:
        raise ValueError("workbench_tls_private_key_invalid") from error


def _read_root_certificate_input(path: Path, *, maximum_bytes: int) -> bytes:
    """保持 root 可信父链并稳定读取公开证书源，允许只读或私有权限。"""
    try:
        with open_trusted_root_parent_v1(path) as (parent, leaf):
            before = os.stat(leaf, dir_fd=parent.descriptor, follow_symlinks=False)
            mode = stat.S_IMODE(before.st_mode)
            if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_uid != 0
                    or before.st_gid != 0 or mode & 0o022 or not 1 <= before.st_size <= maximum_bytes):
                raise OSError("TLS 输入文件身份无效")
            return read_exact_regular_file_v1(
                path, owner_uid=0, owner_gid=0, mode=mode, maximum_bytes=maximum_bytes,
                parent_descriptor=parent.descriptor,
            )
    except OSError as error:
        raise ValueError("HTTPS TLS 输入文件无法安全读取") from error


__all__ = ("verified_certificate_pem", "verified_private_key_pem")
